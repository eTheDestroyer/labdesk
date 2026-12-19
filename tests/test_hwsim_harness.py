"""Static guards for the MS-3 hwsim harness (host/hwsim/ms3_checks.sh): the user's conditions for loading
mac80211_hwsim must stay in the script.  Nothing here runs it (it needs root)."""
import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "host" / "hwsim" / "ms3_checks.sh"
SRC = SCRIPT.read_text()
CODE = "\n".join(line for line in SRC.splitlines() if not line.lstrip().startswith("#"))


def test_syntax():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_fixed_radio_count_and_unload_on_every_exit():
    assert re.search(r"^RADIOS=\d+$", CODE, re.M)
    assert "modprobe mac80211_hwsim radios=$RADIOS" in CODE
    assert "trap 'finish' EXIT INT TERM" in CODE and "modprobe -r mac80211_hwsim" in CODE
    assert "already loaded" in CODE                              # never takes over someone else's hwsim


def test_nothing_persistent():
    for persistent in ("modules-load.d/", "modprobe.d/", "systemctl enable", "nmcli connection", "> /etc"):
        assert persistent not in CODE.replace("grep -rls hwsim /etc/modules-load.d /etc/modprobe.d", "")


def test_only_simulated_radios_in_a_namespace():
    assert '= mac80211_hwsim ] || continue' in CODE               # radios picked by driver only
    assert "wlo1" not in CODE
    assert 'set netns name "$NS"' in CODE and 'ip netns del "$NS"' in CODE
    for tool in ("$HOSTAPD", "$WPAS"):
        for line in CODE.splitlines():
            if f'"{tool}" ' in line and "[ -x" not in line:
                assert "ip netns exec" in line, line
    assert "managed no" in CODE


def test_regdomain_il_for_the_test_and_restored():
    assert '"$IW" reg set IL' in CODE and 'reg set "$PREV_REG"' in CODE
    assert "ieee80211d=0" in CODE                                 # no country element: no intersection
    assert "country_code=IL" in CODE


def test_no_secrets_in_test_networks():
    assert "key_mgmt=NONE" in CODE and "wpa_passphrase" not in CODE and "psk=" not in CODE
