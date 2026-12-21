"""Write configuration to a vJunos: the user's own action (the template dialog asks first).

Kept OUT of ``labdesk_app.probe`` on purpose: the probe stays read-only.  Only ``set``/``delete``/``insert`` lines
are accepted (no ``load``, ``run``, ``request``, ``file``, no shell, one line = one statement).  The session:

    configure exclusive          (refused if someone else holds the configuration)
    <the lines>                  (any 'error' / 'syntax error' / 'missing argument' stops here)
    show | compare               (returned so the user sees what changed)
    commit check
    commit comment "<comment>" and-quit

On any error: ``rollback 0`` + ``exit configuration-mode`` -> nothing changes.  The host key must already be
known (LabDesk's probe stores it on its first read): an unknown or changed key is refused, never added here.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config

_LINE = re.compile(r"^(set|delete|insert) [A-Za-z0-9][\w\-./:,\" ]*$")
_BAD = re.compile(r"(;|\||`|\$\(|\brun\b|\brequest\b|\bload\b|\bfile\b|\bstart\s+shell\b)")
_ERR = re.compile(r"^\s*(error:|syntax error|missing argument|invalid (?:value|ip)|unknown command|"
                  r"configuration check-out failed|commit failed)", re.I | re.M)
PROMPT_CFG = re.compile(r"\n\S+@\S+# ?$")
PROMPT_OP = re.compile(r"\n\S+@\S+> ?$")


def check_line(line: str) -> str:
    from .cfg_templates import proprietary_in, proprietary_text
    found = proprietary_in([line])
    if found:
        raise ValueError(proprietary_text(found, "Junos") + f": {line.strip()!r}")
    s = " ".join(line.split())
    if not _LINE.match(s) or _BAD.search(s):
        raise ValueError(f"not a plain set/delete/insert line: {line!r}")
    return s


@dataclass
class JunosApply:
    ok: bool
    reason: str = ""
    compare: str = ""
    transcript: list[str] = field(default_factory=list)       # what was sent and the device's answers
    seconds: float = 0.0


class _Shell:
    def __init__(self, chan, timeout: float):
        self.chan, self.timeout = chan, timeout

    def read_until(self, pat: re.Pattern, limit: float | None = None) -> str:
        end = time.monotonic() + (limit or self.timeout)
        buf = ""
        while time.monotonic() < end:
            if self.chan.recv_ready():
                buf += self.chan.recv(65535).decode("utf-8", errors="replace")
                if pat.search(buf.replace("\r", "")):
                    return buf.replace("\r", "")
            else:
                time.sleep(0.05)
        raise TimeoutError(f"no prompt after {limit or self.timeout:.0f}s")

    def cmd(self, line: str, pat: re.Pattern = PROMPT_CFG, limit: float | None = None) -> str:
        self.chan.send(line + "\n")
        out = self.read_until(pat, limit)
        # drop the echoed command and the trailing prompt
        lines = out.split("\n")
        if lines and line.strip() and line.strip() in lines[0]:
            lines = lines[1:]
        return "\n".join(lines[:-1]).strip()


def _connect(host: str, user: str, password: str, client_factory=None):
    """(client, "") or (None, reason).  Known host keys only (RejectPolicy); the reason never holds the password."""
    try:
        if client_factory is not None:
            return client_factory(), ""
        import paramiko
        client = paramiko.SSHClient()
        kh = Path(config.KNOWN_HOSTS)
        if kh.exists():
            client.load_host_keys(str(kh))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(hostname=host, port=22, username=user, password=password, timeout=8,
                       banner_timeout=8, auth_timeout=8, allow_agent=False, look_for_keys=False)
        return client, ""
    except Exception as e:  # noqa: BLE001  (never the password)
        name = type(e).__name__
        return None, ("login refused" if "Authentication" in name else
                      "unknown or changed SSH host key (let the probe read the router first)"
                      if name in ("SSHException", "BadHostKeyException") else f"ssh to {host}: {name}")


def apply_set_lines(host: str, user: str, password: str, lines: list[str], comment: str = "LabDesk template",
                    *, timeout: float = 30.0, client_factory=None, dry_run: bool = False) -> JunosApply:
    """Apply ``lines`` in one commit (``dry_run``: stop after 'commit check' and roll back)."""
    try:
        lines = [check_line(x) for x in lines if x.strip()]
    except ValueError as e:
        return JunosApply(False, str(e))
    if not lines:
        return JunosApply(False, "nothing to apply")
    comment = re.sub(r"[^\w .,:/+\-]", "", comment)[:80] or "LabDesk"
    t0 = time.monotonic()
    res = JunosApply(False)
    client, res.reason = _connect(host, user, password, client_factory)
    if client is None:
        return res
    in_cfg = False
    try:
        sh = _Shell(client.invoke_shell(width=250, height=10000), timeout)
        sh.read_until(PROMPT_OP, 15)
        sh.cmd("set cli screen-length 0", PROMPT_OP)
        out = sh.cmd("configure exclusive")
        in_cfg = True
        res.transcript.append("configure exclusive\n" + out)
        if _ERR.search(out) or "locked" in out.lower():
            res.reason = "the configuration is locked by another user: " + out.splitlines()[-1] if out else "locked"
            return res
        for x in lines:
            out = sh.cmd(x)
            res.transcript.append(x + ("\n" + out if out else ""))
            if _ERR.search(out):
                res.reason = f"Junos refused {x!r}: {out.strip().splitlines()[-1] if out.strip() else 'error'}"
                return res
        res.compare = sh.cmd("show | compare")
        out = sh.cmd("commit check", limit=timeout * 2)
        res.transcript.append("commit check\n" + out)
        if _ERR.search(out) or "succeeds" not in out:
            res.reason = "commit check failed: " + (out.strip().splitlines()[-1] if out.strip() else "no answer")
            return res
        if dry_run:
            res.ok, res.reason = True, "commit check passed (dry run, rolled back)"
            return res
        out = sh.cmd(f'commit comment "{comment}" and-quit', PROMPT_OP, limit=timeout * 3)
        res.transcript.append("commit and-quit\n" + out)
        if "commit complete" not in out:
            res.reason = "commit failed: " + (out.strip().splitlines()[-1] if out.strip() else "no answer")
            return res
        in_cfg = False
        res.ok, res.reason = True, f"{len(lines)} line(s) committed"
        return res
    except Exception as e:  # noqa: BLE001
        res.reason = f"{type(e).__name__}: {e}"
        return res
    finally:
        if in_cfg:
            try:                                         # leave nothing behind
                sh.cmd("rollback 0", limit=10)
                sh.cmd("exit configuration-mode", PROMPT_OP, limit=10)
            except Exception:  # noqa: BLE001
                pass
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
        res.seconds = time.monotonic() - t0


def factory_reset(host: str, user: str, password: str, *, mgmt_ip: str, hostname: str, save_backup,
                  timeout: float = 30.0, client_factory=None, dry_run: bool = False) -> JunosApply:
    """Factory default that keeps access (labdesk_app.factory_reset): back up, load factory-default, put the
    login / SSH / management lines back, commit check, commit.  ``save_backup(text) -> path`` must succeed first.
    Transcripts never hold the kept lines (they carry password hashes): only their count."""
    from . import factory_reset as FR
    t0 = time.monotonic()
    res = JunosApply(False)
    client, res.reason = _connect(host, user, password, client_factory)
    if client is None:
        return res
    in_cfg = False
    try:
        sh = _Shell(client.invoke_shell(width=250, height=10000), timeout)
        sh.read_until(PROMPT_OP, 15)
        sh.cmd("set cli screen-length 0", PROMPT_OP)
        current = sh.cmd("show configuration | display set | no-more", PROMPT_OP, limit=timeout * 2)
        if _ERR.search(current) or "set system" not in current:
            res.reason = "could not read the current configuration - nothing was changed"
            return res
        try:
            path = save_backup(current)
        except Exception as e:  # noqa: BLE001
            res.reason = f"backup failed ({e}) - nothing was changed"
            return res
        res.transcript.append(f"backup saved: {path}")
        keep, mgmt_if, problems = FR.junos_keep_access(current, mgmt_ip, hostname, user)
        if problems:
            res.reason = "not reset: " + "; ".join(problems)
            return res
        bad = [x for x in keep if not FR.keep_line_ok(x)]
        if bad:
            res.reason = f"not reset: {len(bad)} kept line(s) are not plain set statements"
            return res
        out = sh.cmd("configure exclusive")
        in_cfg = True
        if _ERR.search(out) or "locked" in out.lower():
            res.reason = "the configuration is locked by another user"
            return res
        out = sh.cmd("load factory-default", limit=timeout)
        res.transcript.append("load factory-default\n" + out)
        if _ERR.search(out):
            res.reason = "load factory-default failed: " + (out.strip().splitlines()[-1] if out.strip() else "error")
            return res
        sh.cmd(f"delete interfaces {mgmt_if}")            # the factory default may put DHCP on it
        for x in keep:
            out = sh.cmd(x)
            if _ERR.search(out):
                res.reason = "Junos refused a kept line (" + x.split(" ")[1] + " " + x.split(" ")[2] + "): " + \
                             (out.strip().splitlines()[-1] if out.strip() else "error")
                return res
        res.transcript.append(f"{len(keep)} kept line(s) set (login, SSH, {mgmt_if})")
        out = sh.cmd("commit check", limit=timeout * 2)
        res.transcript.append("commit check\n" + out)
        if _ERR.search(out) or "succeeds" not in out:
            res.reason = "commit check failed: " + (out.strip().splitlines()[-1] if out.strip() else "no answer")
            return res
        if dry_run:
            res.ok, res.reason = True, "commit check passed (dry run, rolled back)"
            return res
        out = sh.cmd('commit comment "LabDesk factory reset (access kept)" and-quit', PROMPT_OP, limit=timeout * 3)
        res.transcript.append("commit and-quit\n" + out)
        if "commit complete" not in out:
            res.reason = "commit failed: " + (out.strip().splitlines()[-1] if out.strip() else "no answer")
            return res
        in_cfg = False
        res.ok, res.reason = True, f"factory default committed; kept {len(keep)} access line(s); backup {path}"
        return res
    except Exception as e:  # noqa: BLE001
        res.reason = f"{type(e).__name__}: {e}"
        return res
    finally:
        if in_cfg:
            try:
                sh.cmd("rollback 0", limit=10)
                sh.cmd("exit configuration-mode", PROMPT_OP, limit=10)
            except Exception:  # noqa: BLE001
                pass
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
        res.seconds = time.monotonic() - t0
