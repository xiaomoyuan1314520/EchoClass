"""局域网 IP 探测与自签 HTTPS 证书工具（供手机扫码同屏与可选无线麦克风使用）。"""
from __future__ import annotations

import datetime
import ipaddress
import re
import socket
import subprocess
import sys
from pathlib import Path

_TUN_BENCHMARK_NET = ipaddress.IPv4Network("198.18.0.0/15")
_VIRTUAL_ADAPTER_RE = re.compile(
    r"(?:vmware|vmnet|virtualbox|vbox|vethernet|wsl|hyper-v|clash|meta|mihomo|sing-box|tailscale|zerotier|wireguard|tun|tap|loopback)",
    re.IGNORECASE,
)
_WLAN_ADAPTER_RE = re.compile(r"(?:wlan|wi-?fi|wireless|无线)", re.IGNORECASE)
_ETH_ADAPTER_RE = re.compile(r"(?:ethernet|以太网)", re.IGNORECASE)
_IPV4_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})")


def _is_usable_lan_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(ip_text)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return False
    if ip in _TUN_BENCHMARK_NET:
        return False
    return True


def _adapter_rank(adapter_name: str, ip_text: str) -> tuple[int, int, str]:
    is_virtual = bool(_VIRTUAL_ADAPTER_RE.search(adapter_name or ""))
    if not is_virtual:
        if _WLAN_ADAPTER_RE.search(adapter_name or ""):
            iface_tier = 0
        elif _ETH_ADAPTER_RE.search(adapter_name or ""):
            iface_tier = 1
        else:
            iface_tier = 2
    else:
        iface_tier = 9

    ip = ipaddress.IPv4Address(ip_text)
    if ip_text.startswith("192.168."):
        ip_tier = 0
    elif ip_text.startswith("10."):
        ip_tier = 1
    elif ip.is_private:
        ip_tier = 2
    else:
        ip_tier = 3
    return (iface_tier, ip_tier, ip_text)


def parse_windows_ipconfig(output: str) -> list[str]:
    """从 Windows ipconfig 输出提取可用局域网 IPv4，物理 WLAN/以太网优先于虚拟网卡。"""
    current_adapter = ""
    candidates: dict[str, tuple[int, int, str]] = {}
    for raw_line in (output or "").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not raw_line[0].isspace() and stripped.endswith(":"):
            current_adapter = stripped[:-1].strip()
            continue
        if "ipv4" in stripped.lower():
            match = _IPV4_RE.search(stripped)
            if match:
                ip_text = match.group(1)
                if _is_usable_lan_ip(ip_text):
                    rank = _adapter_rank(current_adapter, ip_text)
                    prev = candidates.get(ip_text)
                    if prev is None or rank < prev:
                        candidates[ip_text] = rank
    if not candidates:
        return []
    physical = [ip for ip, rank in sorted(candidates.items(), key=lambda kv: kv[1]) if rank[0] < 9]
    if physical:
        return physical
    return [ip for ip, _ in sorted(candidates.items(), key=lambda kv: kv[1])]


def detect_lan_ips() -> list[str]:
    """探测本机可用的局域网 IPv4 地址（优先物理 Wi-Fi/以太网，过滤代理 TUN 与虚拟网卡）。"""
    if sys.platform.startswith("win"):
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(
                ["ipconfig"],
                text=True,
                errors="ignore",
                timeout=3.0,
                creationflags=creationflags,
            )
            win_ips = parse_windows_ipconfig(out)
            if win_ips:
                return win_ips
        except Exception:  # noqa: BLE001
            pass

    found: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            primary = sock.getsockname()[0]
            if _is_usable_lan_ip(primary):
                found.add(primary)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidate = info[4][0]
            if _is_usable_lan_ip(candidate):
                found.add(candidate)
    except OSError:
        pass

    return sorted(found, key=lambda ip: _adapter_rank("", ip))


def build_lan_info(host: str, port: int, *, https: bool = False) -> dict:
    """构建传递给前端与控制面板的局域网访问信息。"""
    clean_host = (host or "").strip()
    lan_enabled = clean_host in ("0.0.0.0", "::", "") or (
        not clean_host.startswith("127.") and clean_host != "localhost"
    )
    scheme = "https" if https else "http"
    if lan_enabled:
        if clean_host in ("0.0.0.0", "::", ""):
            ips = detect_lan_ips()
        else:
            ips = [clean_host]
        urls = [f"{scheme}://{ip}:{port}/" for ip in ips]
        if not urls:
            urls = [f"{scheme}://127.0.0.1:{port}/"]
    else:
        urls = [f"{scheme}://127.0.0.1:{port}/"]
    return {
        "lan_enabled": lan_enabled,
        "https": https,
        "port": int(port),
        "primary_url": urls[0],
        "urls": urls,
    }


def ensure_self_signed_cert(cert_dir: Path, ips: list[str] | None = None) -> tuple[Path, Path]:
    """按需生成本机及局域网 IP 的自签 HTTPS 证书，供手机浏览器的麦克风授权使用。"""
    cert_dir = Path(cert_dir)
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    cert_dir.mkdir(parents=True, exist_ok=True)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "EchoClass Local"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    san_entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
    ]
    for raw_ip in ips or detect_lan_ips():
        try:
            san_entries.append(x509.IPAddress(ipaddress.IPv4Address(raw_ip)))
        except ValueError:
            continue

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(private_key, hashes.SHA256())
    )

    key_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    key_path.write_bytes(key_bytes)
    cert_path.write_bytes(cert_bytes)
    return cert_path, key_path
