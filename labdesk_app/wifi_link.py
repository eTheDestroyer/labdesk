"""What a signal level means for a phone: signal-to-noise, expected speed and the link back (pure Python).

The Radio realism council's link layer, kept deliberately simple and stated as assumptions:

* **Client.** A phone with two antennas (2x2), transmitting 15 dBm EIRP (14 dBm at 6 GHz).  The access point
  hears the phone over the same path, so the phone's signal at the access point is ``client EIRP - path loss``
  with ``path loss = AP EIRP - RSSI``.  Where the phone's signal is the weaker one, *the uplink limits* the
  link: the phone sees bars but its uploads (and its TCP acknowledgements) crawl.
* **Noise.** -95 dBm in 20 MHz, +3 dB for every doubling of the channel width (thermal noise plus a typical
  receiver noise figure).  SNR = signal - noise.
* **Speed.** 802.11ax (Wi-Fi 6) receiver minimum sensitivities (IEEE 802.11-2021 table 27-51) pick the highest
  rate the weaker direction can sustain; rates are 2 spatial streams, 0.8 us guard interval.  Because the
  model's own spread is about +-5 dB (ITU-R P.1238), the speed is given as a range: the rate at the signal
  minus the spread and at the signal plus the spread.  Real throughput is about 60-70 % of the PHY rate.
* **Channel widths**: the radio's own (``width``), else as installed by default: 20 MHz at 2.4 GHz, 80 MHz at
  5 and 6 GHz.
* **Interference** (``wifi_interference``), when given, adds to the noise: the rate then follows the SINR, as
  if the signal were that much weaker.  Without it, no other network is counted.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import wifi_site as ws

CLIENT_EIRP_DBM = {"2.4": 15.0, "5": 15.0, "6": 14.0}
K_BOLTZMANN = 1.380649e-23                                   # exact SI (J/K)
TEMP_K = 290.0                                               # IEEE standard noise temperature (K)
RX_NOISE_FIGURE_DB = 6.0                                     # typical smartphone Wi-Fi 6 receiver noise figure (dB)
NOISE_20MHZ_DBM = 10.0 * math.log10(K_BOLTZMANN * TEMP_K * 20e6 * 1e3) + RX_NOISE_FIGURE_DB  # -94.967 dBm
WIDTH_MHZ = {"2.4": 20, "5": 80, "6": 80}
# Occupied OFDM signal bandwidth (MHz) for 802.11ax (242/484/996/1992 tones * 78.125 kHz)
OCCUPIED_BW_MHZ = {20: 18.90625, 40: 37.8125, 80: 77.8125, 160: 155.625}
MAC_EFFICIENCY = 0.65                                        # typical 802.11ax A-MPDU MAC/TCP efficiency
# 802.11ax minimum sensitivity at 20 MHz (dBm), MCS 0..11 (IEEE 802.11ax-2021 Table 27-51)
SENSITIVITY_20 = (-82, -79, -77, -74, -70, -66, -65, -64, -59, -57, -54, -52)
# PHY rate (Mbit/s) for 2 spatial streams, 0.8 us GI, MCS 0..11, by channel width (IEEE 802.11ax Table 27-94..97)
RATE_2SS = {
    20: (17.2, 34.4, 51.6, 68.8, 103.2, 137.6, 154.9, 172.1, 206.5, 229.4, 258.1, 286.8),
    40: (34.4, 68.8, 103.2, 137.6, 206.5, 275.3, 309.7, 344.1, 412.9, 458.8, 516.2, 573.5),
    80: (72.1, 144.1, 216.2, 288.2, 432.4, 576.5, 648.5, 720.6, 864.7, 960.8, 1080.9, 1201.0),
    160: (144.1, 288.2, 432.4, 576.5, 864.7, 1152.9, 1297.1, 1441.2, 1729.4, 1921.6, 2161.8, 2402.0),
}


def _doublings(width: int) -> int:
    return {20: 0, 40: 1, 80: 2, 160: 3}.get(width, 0)


def _width(band: str, width: int | None) -> int:
    return width if width in (20, 40, 80, 160) else WIDTH_MHZ.get(band, 20)


def noise_floor(band: str, width: int | None = None) -> float:
    """Exact receiver noise floor (dBm): k_B * T * B + NF."""
    return NOISE_20MHZ_DBM + 10.0 * math.log10(_width(band, width) / 20.0)


def phy_mcs(rssi: float, band: str, width: int | None = None) -> int:
    """Highest 802.11ax MCS index (0..11) sustainable at ``rssi`` dBm; -1 below MCS0."""
    width = _width(band, width)
    shift = 3.0 * _doublings(width)
    best = -1
    for mcs, sens in enumerate(SENSITIVITY_20):
        if rssi >= sens + shift:
            best = mcs
    return best


def phy_rate(rssi: float, band: str, width: int | None = None) -> float:
    """Highest 2x2 PHY rate (Mbit/s) a receiver gets at ``rssi`` dBm; 0 below the lowest rate."""
    width = _width(band, width)
    mcs = phy_mcs(rssi, band, width)
    return RATE_2SS[width][mcs] if mcs >= 0 else 0.0


def shannon_capacity(sinr_db: float, width: int, streams: int = 2) -> float:
    """MIMO Shannon-Hartley theoretical capacity bound (Mbit/s) for ``streams`` spatial streams."""
    if sinr_db <= -30.0:
        return 0.0
    bw = OCCUPIED_BW_MHZ.get(width, float(width) * 0.95)
    return streams * bw * math.log2(1.0 + 10.0 ** (sinr_db / 10.0))


@dataclass(frozen=True)
class Link:
    down_dbm: float              # the access point at the phone
    up_dbm: float                # the phone at the access point
    snr_db: float                # SINR of the weaker direction (dB)
    uplink_limits: bool          # the phone is heard worse than it hears
    rate_lo: float               # Mbit/s, at the weaker signal minus the model's spread
    rate_hi: float               # ... plus the spread
    spread_db: float
    band: str

    width: int = 0               # MHz (0 = the band's usual)
    interference_db: float = 0.0  # how much interference raises the noise floor
    mcs: int = -1                # nominal 802.11ax MCS index (0..11, -1 = none)
    down_snr_db: float = 0.0     # downlink SINR at the phone (dB)
    up_snr_db: float = 0.0       # uplink SINR at the AP (dB)
    mac_mbps: float = 0.0        # estimated real MAC/TCP throughput (Mbit/s) with airtime contention
    shannon_mbps: float = 0.0    # 2x2 MIMO Shannon capacity ceiling (Mbit/s)

    def speed_text(self) -> str:
        if self.rate_hi <= 0.0:
            if self.uplink_limits and phy_rate(self.down_dbm + self.spread_db - self.interference_db, self.band,
                                               self.width) > 0.0:
                return "no link: the phone hears the AP, the AP cannot hear the phone"
            return "no connection"
        lo, hi = round(self.rate_lo), round(self.rate_hi)
        return f"up to {hi} Mbit/s" if lo == hi else (f"0-{hi} Mbit/s" if lo == 0 else f"{lo}-{hi} Mbit/s")


def link(site: ws.Site, rssi: float, ap, interference_dbm: float | None = None,
         sharing: int = 0) -> Link | None:
    """The link between ``ap`` (an access point or an ``Emitter``) and a phone where its signal is ``rssi`` dBm
    (None without one).  ``interference_dbm``: what other radios put into the channel, if counted.
    ``sharing``: number of other active radios sharing the channel via CSMA/CA."""
    if ap is None:
        return None
    width = _width(ap.band, getattr(ap, "width", None))
    path_loss = ap.tx_dbm - rssi
    up = CLIENT_EIRP_DBM.get(ap.band, 15.0) - path_loss
    weaker = min(rssi, up)
    spread = ws.UNCERTAINTY_DB.get(site.clutter, 5.0)
    noise = noise_floor(ap.band, width)
    rise = 0.0
    if interference_dbm is not None and interference_dbm > ws.NO_SIGNAL:
        rise = 10.0 * math.log10(1.0 + 10.0 ** ((interference_dbm - noise) / 10.0))
    eff = weaker - rise
    down_snr = rssi - rise - noise
    up_snr = up - rise - noise
    mcs = phy_mcs(eff, ap.band, width)
    nom_phy = RATE_2SS[width][mcs] if mcs >= 0 else 0.0
    mac = nom_phy * MAC_EFFICIENCY / max(1, 1 + int(sharing))
    return Link(rssi, up, eff - noise, up < rssi, phy_rate(eff - spread, ap.band, width),
                phy_rate(eff + spread, ap.band, width), spread, ap.band, width, rise,
                mcs, down_snr, up_snr, mac, shannon_capacity(eff - noise, width))
