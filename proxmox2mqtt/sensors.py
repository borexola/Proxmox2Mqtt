"""Host sensors read from sysfs: temperatures, fans, CPU power and the Intel iGPU. Read-only.

Works on the Proxmox host and inside an LXC container on it (sysfs hwmon, drm and powercap are
the host's own). Nothing here writes; files that cannot be read are skipped.

Reading kinds: temperature (°C), fan (rpm), power (W), percent (%), frequency (MHz), voltage (V),
current (A), count (no unit, only goes up: throttle events, memory and PCIe errors) and gauge (no unit,
goes up and down: disks missing from a software RAID).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("proxmox2mqtt.sensors")

TEMPERATURE, FAN, POWER, PERCENT, FREQUENCY = "temperature", "fan", "power", "percent", "frequency"
VOLTAGE, CURRENT, COUNT, GAUGE = "voltage", "current", "count", "gauge"
UNITS = {TEMPERATURE: "°C", FAN: "rpm", POWER: "W", PERCENT: "%", FREQUENCY: "MHz", VOLTAGE: "V", CURRENT: "A", COUNT: None, GAUGE: None}
WHOLE_DISK = re.compile(r"^(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|hd[a-z]+|xvd[a-z]+|mmcblk\d+)$")


@dataclass
class Reading:
    key: str  # stable id, e.g. cpu_package, nvme_kingston_snv2s2000g_composite, fan_nct6798_2
    name: str  # for people, e.g. "CPU package temperature"
    kind: str
    value: float
    limit: float | None = None  # temperatures: the chip's own critical limit (°C), when it has a believable one

    @property
    def unit(self) -> str | None:
        return UNITS[self.kind]


@dataclass
class BlockStats:
    read_rate: float  # bytes per second
    write_rate: float
    busy: float  # percent


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "x"


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _num(path: Path) -> float | None:
    text = _read(path)
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


BOARD_CHIPS = ("nct", "it8", "it6", "f71", "w83", "asus", "dell_smm", "thinkpad")
RAM_CHIPS = ("spd5118", "jc42")
NIC_CHIPS = ("r8169", "igc", "igb", "ixgbe", "e1000e", "i40e", "ice", "mlx", "bnxt", "atlantic", "tg3")


def _board(chip: str) -> str:
    return "Board" if chip.startswith(BOARD_CHIPS) else ""


def _chip_name(chip: str, dev_id: str, label: str | None, idx: str) -> str:
    if _board(chip):
        return f"Board {label or 'temp ' + idx}"
    if chip.startswith(RAM_CHIPS):
        return f"RAM {dev_id or idx}"
    if chip.startswith(NIC_CHIPS):
        return f"NIC {chip.split('_')[0]} {dev_id or idx}".strip()
    if chip == "acpitz":
        return f"ACPI zone {idx}"
    if chip.startswith("pch_"):
        return "PCH"
    if chip == "k10temp":
        return f"CPU {label or idx}"
    if chip == "amdgpu":
        return f"AMD GPU {label or idx}"
    return f"{chip} {label or 'temp ' + idx}"


class HostSensors:
    """Reads the host's sensors. Keeps counters between reads to turn energy into power."""

    def __init__(self, root: str = "/sys") -> None:
        self.root = Path(root)
        self._energy: dict[str, tuple[float, float]] = {}  # key -> (time, counter)
        self._seen_fans: set[str] = set()
        self._block: dict[str, tuple[float, float, float, float]] = {}
        self._net: dict[str, tuple[float, float, float]] = {}  # cards -> (time, received, sent)
        self._pci: dict[str, float] = {}  # PCI address -> uncorrected errors, to name the device in the log

    def available(self) -> bool:
        return any((self.root / "class/hwmon").glob("hwmon*"))

    def read(self, now: float | None = None) -> list[Reading]:
        now = time.monotonic() if now is None else now
        out: list[Reading] = []
        try:
            self._hwmon(out, now)
        except OSError as exc:
            log.debug("hwmon: %s", exc)
        try:
            self._rapl(out, now)
        except OSError as exc:
            log.debug("rapl: %s", exc)
        try:
            self._igpu(out, now)
        except OSError as exc:
            log.debug("igpu: %s", exc)
        try:
            self._cpu(out)
        except OSError as exc:
            log.debug("cpu: %s", exc)
        try:
            self._edac(out)
        except OSError as exc:
            log.debug("edac: %s", exc)
        try:
            self._pci_errors(out)
        except OSError as exc:
            log.debug("pci: %s", exc)
        try:
            self._raid(out)
        except OSError as exc:
            log.debug("raid: %s", exc)
        # AMD has no coretemp: its k10temp control temperature stands in for the package temperature.
        if not any(r.key == "cpu_package" for r in out):
            amd = [r for r in out if r.key.startswith("temp_k10temp") and r.name.startswith(("CPU Tctl", "CPU Tdie"))]
            if amd:
                out.append(Reading("cpu_package", "CPU package temperature", TEMPERATURE, max(r.value for r in amd)))
        # Unique keys (two identical chips): keep the first.
        seen: set[str] = set()
        return [r for r in out if not (r.key in seen or seen.add(r.key))]

    # ---- hwmon ---------------------------------------------------------------------

    def _rate(self, key: str, now: float, counter: float | None, scale: float) -> float | None:
        if counter is None:
            return None
        before = self._energy.get(key)
        self._energy[key] = (now, counter)
        if not before or now <= before[0] or counter < before[1]:
            return None
        return round((counter - before[1]) / (now - before[0]) * scale, 1)

    def _hwmon(self, out: list[Reading], now: float) -> None:
        base = self.root / "class/hwmon"
        for hw in sorted(base.glob("hwmon*"), key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else 0):
            chip = _read(hw / "name") or hw.name
            dev_id = ""
            dev = hw / "device"
            if dev.exists():
                dev_id = dev.resolve().name
            if chip == "coretemp":
                self._coretemp(hw, out)
            elif chip == "nvme":
                model = _read(dev / "model") or dev_id or hw.name
                for t in sorted(hw.glob("temp*_input")):
                    label = _read(t.with_name(t.name.replace("_input", "_label"))) or t.name[:-6]
                    v = _num(t)
                    if v is not None and label.lower() == "composite":
                        out.append(Reading(f"nvme_{_slug(model)}_{_slug(dev_id)}", f"NVMe {model} ({dev_id}) temperature", TEMPERATURE, round(v / 1000, 1)))
            elif chip in ("i915", "xe"):
                v = self._rate(f"hwmon_{chip}", now, _num(hw / "energy1_input"), 1e-6)
                if v is not None:
                    out.append(Reading("igpu_power", "iGPU power", POWER, v))
            elif chip == "drivetemp":
                # SATA drive temperature without SMART polling.
                v = _num(hw / "temp1_input")
                model = _read(dev / "model") or dev_id
                if v is not None:
                    out.append(Reading(f"drive_{_slug(model)}_{_slug(dev_id)}", f"Drive {model} temperature", TEMPERATURE, round(v / 1000, 1)))
            else:
                self._generic(chip, hw, dev_id, out)

    @staticmethod
    def _coretemp(hw: Path, out: list[Reading]) -> None:
        package, cores = None, []
        for t in hw.glob("temp*_input"):
            label = _read(t.with_name(t.name.replace("_input", "_label"))) or ""
            v = _num(t)
            if v is None:
                continue
            if label.startswith("Package"):
                package = v / 1000 if package is None else max(package, v / 1000)
            elif label.startswith("Core"):
                cores.append(v / 1000)
        if package is not None:
            out.append(Reading("cpu_package", "CPU package temperature", TEMPERATURE, round(package, 1)))
        if cores:
            out.append(Reading("cpu_core_max", "CPU hottest core temperature", TEMPERATURE, round(max(cores), 1)))
            out.append(Reading("cpu_core_avg", "CPU average core temperature", TEMPERATURE, round(sum(cores) / len(cores), 1)))

    def _generic(self, chip: str, hw: Path, dev_id: str, out: list[Reading]) -> None:
        """Board chips (nct67xx, it87 ...), RAM, NICs, ACPI zones, PCH, power supplies: temperatures, fans,
        labelled voltages, power and current."""
        ident = _slug(f"{chip}_{dev_id}") if dev_id and chip != "acpitz" else _slug(chip)
        for t in sorted(hw.glob("temp*_input")):
            v = _num(t)
            if v is None:
                continue
            v /= 1000
            if not 1 <= v <= 125:  # unconnected inputs read 0, -62 or 127
                continue
            idx = t.name[4:-6]
            label = _read(hw / f"temp{idx}_label")
            # Only a critical limit that makes sense: unset ones read 0, 127 or far above anything real.
            crit = _num(hw / f"temp{idx}_crit")
            limit = round(crit / 1000, 1) if crit is not None and 40 <= crit / 1000 <= 125 else None
            out.append(Reading(f"temp_{ident}_{idx}", f"{_chip_name(chip, dev_id, label, idx)} temperature", TEMPERATURE, round(v, 1), limit))
        for f in sorted(hw.glob("fan*_input")):
            v = _num(f)
            idx = f.name[3:-6]
            key = f"fan_{ident}_{idx}"
            if v is None:
                continue
            if v <= 0 and key not in self._seen_fans:  # header with nothing on it
                continue
            self._seen_fans.add(key)
            label = _read(hw / f"fan{idx}_label") or f"Fan {idx}"
            out.append(Reading(key, f"{_board(chip)} {label}" if _board(chip) else f"{chip} {label}", FAN, v))
        owner = _board(chip) or chip
        # Only labelled voltages: unlabelled inputs need board-specific scaling to mean anything.
        for i in sorted(hw.glob("in*_input")):
            idx = i.name[2:-6]
            label = _read(hw / f"in{idx}_label")
            v = _num(i)
            if label and v is not None and v > 0:
                out.append(Reading(f"volt_{ident}_{idx}", f"{owner} {label}", VOLTAGE, round(v / 1000, 3)))
        # Power supplies and GPUs that report their own power (microwatts) and current (milliamperes).
        seen_power: set[str] = set()
        for f in sorted(hw.glob("power*_input")) + sorted(hw.glob("power*_average")):
            idx = f.name[5:].split("_")[0]
            v = _num(f)
            if v is None or v < 0 or idx in seen_power:
                continue
            seen_power.add(idx)
            label = _read(hw / f"power{idx}_label") or f"power {idx}"
            out.append(Reading(f"power_{ident}_{idx}", f"{owner} {label}", POWER, round(v / 1e6, 1)))
        for f in sorted(hw.glob("curr*_input")):
            idx = f.name[4:-6]
            v = _num(f)
            if v is None:
                continue
            label = _read(hw / f"curr{idx}_label") or f"current {idx}"
            out.append(Reading(f"curr_{ident}_{idx}", f"{owner} {label}", CURRENT, round(v / 1000, 2)))

    # ---- CPU frequency and throttling, memory errors ---------------------------------------

    def _cpu_dirs(self) -> list[Path]:
        """Every CPU's directory. In a container, lxcfs lists only the CPUs the container may run on under
        devices/system/cpu, so the names also come from bus/cpu/devices, which lists them all."""
        base = self.root / "devices/system/cpu"
        names = {p.name for p in base.glob("cpu[0-9]*")} | {p.name for p in (self.root / "bus/cpu/devices").glob("cpu[0-9]*")}
        return [base / n for n in sorted(names, key=lambda n: int(n[3:]) if n[3:].isdigit() else 0)]

    def _cpu(self, out: list[Reading]) -> None:
        base = self.root / "devices/system/cpu"
        cpus = self._cpu_dirs()
        # One cpufreq policy per core (or group of cores); the per-CPU files are the same values.
        freqs = [f for f in (_num(p) for p in base.glob("cpufreq/policy[0-9]*/scaling_cur_freq")) if f]
        if not freqs:
            freqs = [f for f in (_num(cpu / "cpufreq/scaling_cur_freq") for cpu in cpus) if f]
        if freqs:
            out.append(Reading("cpu_freq_avg", "CPU average frequency", FREQUENCY, round(sum(freqs) / len(freqs) / 1000)))
            out.append(Reading("cpu_freq_max", "CPU highest core frequency", FREQUENCY, round(max(freqs) / 1000)))
        # Package throttling is counted once per package; read it from the first CPU of each.
        packages: dict[str, float] = {}
        core = 0.0
        found = False
        for cpu in cpus:
            tt = cpu / "thermal_throttle"
            c = _num(tt / "core_throttle_count")
            if c is not None:
                found = True
                core += c
            p = _num(tt / "package_throttle_count")
            pkg = _read(cpu / "topology/physical_package_id") or "0"
            if p is not None:
                packages[pkg] = p
        if found or packages:
            out.append(Reading("cpu_throttle_package", "CPU package throttle events", COUNT, sum(packages.values())))
            out.append(Reading("cpu_throttle_core", "CPU core throttle events", COUNT, core))

    def _edac(self, out: list[Reading]) -> None:
        mcs = list((self.root / "devices/system/edac/mc").glob("mc[0-9]*"))
        if not mcs:
            return
        ce = sum(_num(mc / "ce_count") or 0 for mc in mcs)
        ue = sum(_num(mc / "ue_count") or 0 for mc in mcs)
        out.append(Reading("mem_errors_corrected", "Memory corrected errors (ECC)", COUNT, ce))
        out.append(Reading("mem_errors_uncorrected", "Memory uncorrected errors (ECC)", COUNT, ue))

    def _pci_errors(self, out: list[Reading]) -> None:
        """PCIe Advanced Error Reporting counters, summed over all devices (NVMe, GPU, NIC, bridges)."""
        totals = {"aer_dev_correctable": 0.0, "aer_dev_nonfatal": 0.0, "aer_dev_fatal": 0.0}
        found = False
        for dev in (self.root / "bus/pci/devices").glob("*"):
            bad = 0.0
            for name in totals:
                text = _read(dev / name)
                if text is None:
                    continue
                m = re.search(r"^TOTAL_ERR_\w+\s+(\d+)", text, re.MULTILINE)
                if not m:
                    continue
                found = True
                totals[name] += float(m.group(1))
                if name != "aer_dev_correctable":
                    bad += float(m.group(1))
            if bad > self._pci.get(dev.name, bad):
                log.warning("PCIe device %s reports uncorrected errors: %g in total", dev.name, bad)
            self._pci[dev.name] = bad
        if found:
            out.append(Reading("pci_errors_corrected", "PCIe corrected errors", COUNT, totals["aer_dev_correctable"]))
            out.append(Reading("pci_errors_uncorrected", "PCIe uncorrected errors", COUNT, totals["aer_dev_nonfatal"] + totals["aer_dev_fatal"]))

    def _raid(self, out: list[Reading]) -> None:
        """Linux software RAID (md): how many member disks each array is missing."""
        for md in sorted((self.root / "block").glob("md[0-9]*")):
            degraded = _num(md / "md/degraded")
            if degraded is not None:
                out.append(Reading(f"raid_{_slug(md.name)}_degraded", f"RAID {md.name} missing disks", GAUGE, degraded))

    # ---- disk I/O -------------------------------------------------------------------------

    def has_net(self, name: str) -> bool:
        return (self.root / "class/net" / name).exists()

    def read_net(self, names: list[str], now: float | None = None) -> tuple[float, float] | None:
        """Received and sent bytes per second over these network cards, or None when they are not all visible
        here (inside a container /sys/class/net holds the container's own network) or on the first read."""
        now = time.monotonic() if now is None else now
        if not names:
            return None
        rx = tx = 0.0
        for name in names:
            stats = self.root / "class/net" / name / "statistics"
            r, t = _num(stats / "rx_bytes"), _num(stats / "tx_bytes")
            if r is None or t is None:
                return None
            rx, tx = rx + r, tx + t
        key = "net:" + ",".join(sorted(names))
        before = self._net.get(key)
        self._net[key] = (now, rx, tx)
        if not before or now <= before[0] or rx < before[1] or tx < before[2]:
            return None
        dt = now - before[0]
        return round((rx - before[1]) / dt, 1), round((tx - before[2]) / dt, 1)

    def read_block(self, now: float | None = None) -> dict[str, BlockStats]:
        """Per whole disk (sda, nvme0n1 ...): read and write bytes per second and busy %."""
        now = time.monotonic() if now is None else now
        out: dict[str, BlockStats] = {}
        try:
            devices = list((self.root / "block").iterdir())
        except OSError:
            return out
        for dev in devices:
            if not WHOLE_DISK.match(dev.name):
                continue
            text = _read(dev / "stat")
            if not text:
                continue
            f = text.split()
            if len(f) < 10:
                continue
            try:
                sectors_r, sectors_w, ticks = float(f[2]), float(f[6]), float(f[9])
            except ValueError:
                continue
            key = f"block_{dev.name}"
            before = self._block.get(key)
            self._block[key] = (now, sectors_r, sectors_w, ticks)
            if not before or now <= before[0]:
                continue
            dt = now - before[0]
            dr, dw, dtk = sectors_r - before[1], sectors_w - before[2], ticks - before[3]
            if dr < 0 or dw < 0 or dtk < 0:  # counters reset (device re-added)
                continue
            out[dev.name] = BlockStats(round(dr * 512 / dt, 1), round(dw * 512 / dt, 1), round(min(100.0, dtk / (dt * 10)), 1))
        return out

    # ---- CPU power (RAPL) -------------------------------------------------------------

    def _rapl(self, out: list[Reading], now: float) -> None:
        for zone in sorted((self.root / "class/powercap").glob("intel-rapl:[0-9]")):
            name = _read(zone / "name") or zone.name
            if not name.startswith("package"):
                continue
            counter = _num(zone / "energy_uj")  # root-only on most kernels; skipped when unreadable
            wrap = _num(zone / "max_energy_range_uj")
            key = f"rapl_{zone.name}"
            before = self._energy.get(key)
            v = None
            if counter is not None:
                self._energy[key] = (now, counter)
                if before and now > before[0]:
                    delta = counter - before[1]
                    if delta < 0 and wrap:  # the counter wrapped around
                        delta += wrap
                    if delta >= 0:
                        v = round(delta / (now - before[0]) * 1e-6, 1)
            if v is not None:
                suffix = "" if name == "package-0" else f" {name.split('-')[-1]}"
                out.append(Reading(f"cpu_power{suffix.strip()}", f"CPU package power{suffix}", POWER, v))

    # ---- Intel iGPU ---------------------------------------------------------------------

    def _igpu(self, out: list[Reading], now: float) -> None:
        for card in sorted((self.root / "class/drm").glob("card[0-9]")):
            driver = (card / "device/driver")
            drv = driver.resolve().name if driver.exists() else ""
            if drv == "i915":
                gt = card / "gt/gt0"
                freq = _num(gt / "rps_act_freq_mhz")
                if freq is None:
                    freq = _num(card / "gt_act_freq_mhz")
                rc6 = _num(gt / "rc6_residency_ms")
                if rc6 is None:
                    rc6 = _num(card / "power/rc6_residency_ms")
            elif drv == "xe":
                gt = card / "device/tile0/gt0"
                freq = _num(gt / "freq0/act_freq")
                rc6 = _num(gt / "gtidle/idle_residency_ms")
            else:
                continue
            if freq is not None:
                out.append(Reading("igpu_frequency", "iGPU frequency", FREQUENCY, freq))
            # Busy = the share of wall time the GPU was not in its idle (RC6) state.
            if rc6 is not None:
                key = "igpu_rc6"
                before = self._energy.get(key)
                self._energy[key] = (now, rc6)
                if before and now > before[0] and rc6 >= before[1]:
                    idle = (rc6 - before[1]) / ((now - before[0]) * 1000)
                    out.append(Reading("igpu_busy", "iGPU busy", PERCENT, round(min(100.0, max(0.0, 100 * (1 - idle))), 1)))
            return  # the first Intel GPU only
