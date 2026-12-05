#!/usr/bin/env python3
"""
Автоматическое развёртывание и полная проверка стенда Модуля А (v2)
(Observability: Grafana, Loki, Tempo, Mimir + Prometheus + Grafana Alloy + HotROD + Nginx)
на гипервизоре Proxmox VE / Альт Виртуализация PVE.

Запуск на хосте Proxmox от root:
    python3 deploy_module_a_v2.py

Запуск прямо со своего компа (ALT Linux / Windows) — сам закинет ключ, скрипт (и addons.iso),
развернёт всё на Proxmox, пропишет ~/.ssh/config на твоём компе и проверит доступ:
    python3 deploy_module_a_v2.py --pve root@10.0.70.236

Рекомендуется в фоне (установка пакетов с зеркала может идти 25–35 минут):
    nohup python3 -u deploy_module_a_v2.py > /root/deploy.log 2>&1 &
    tail -f /root/deploy.log

Повторный запуск только проверок по заданиям 1–8 (без переустановки):
    python3 deploy_module_a_v2.py --keep-existing --from-step verify
"""

import argparse
import base64
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


# ==============================================================================
# БЛОК НАСТРОЕК (МЕНЯТЬ ПОД СВОЙ СТЕНД ЗДЕСЬ)
# ==============================================================================

# 1. Пути к ISO и установочным файлам
# Скрипт сначала ищет ADDONS_ISO_NAME в папке рядом с собой, затем в ADDONS_ISO_PATHS
ADDONS_ISO_NAME = "addons.iso"
ADDONS_ISO_PATHS = [
    f"/var/lib/vz/template/iso/{ADDONS_ISO_NAME}",
    f"/root/{ADDONS_ISO_NAME}",
]
PREFER_ISO_ARTIFACTS = True           # True: брать образы из найденного ISO в первую очередь

TEMPO_VERSION = "3.0.3"
TEMPO_RPM_URL = (
    f"https://github.com/grafana/tempo/releases/download/"
    f"v{TEMPO_VERSION}/tempo_{TEMPO_VERSION}_linux_amd64.rpm"
)

ISO_QCOW2_FILENAME = "alt-p11-cloud-x86_64.qcow2"
ISO_HOTROD_TAR_FILENAME = "hotrod-image.tar"
ISO_TEMPO_RPM_FILENAME = f"tempo_{TEMPO_VERSION}_linux_amd64.rpm"

QCOW2_PATHS = [
    f"/var/lib/vz/import/{ISO_QCOW2_FILENAME}",
    f"/mnt/{ISO_QCOW2_FILENAME}",
]
HOTROD_TAR_PATHS = [
    f"/var/lib/vz/import/{ISO_HOTROD_TAR_FILENAME}",
]
HOTROD_FALLBACK_IMAGE = "jaegertracing/example-hotrod:latest"

# 2. Параметры Proxmox и сети (SDN / Bridge)
PROXMOX_STORAGE = "local-lvm"

# Поиск существующей сети (VNet или Linux-мост). Скрипт проверяет имена по порядку:
PROXMOX_BRIDGE = "cloud"
SEARCH_BRIDGE_NAMES = ["cloud", "cloudz"]

# Если сеть из SEARCH_BRIDGE_NAMES не найдена — создать SDN-зону, VNet и подсеть автоматически:
CREATE_SDN_IF_MISSING = True
CREATE_SDN_ZONE_NAME = "cloudz"       # Имя SDN-зоны (тип simple), если придётся создавать
CREATE_SDN_VNET_NAME = "cloud"        # Имя VNet (моста для ВМ), если придётся создавать
CREATE_SDN_SNAT = True                # Включить SNAT (NAT в интернет для ВМ)

# Подсеть и шлюз:
# Если SUBNET_CIDR / GATEWAY_IP пустые (""), при найденной сети берутся её текущие параметры,
# а при создании новой SDN используются DEFAULT_NEW_SUBNET_CIDR и DEFAULT_NEW_GATEWAY_IP.
SUBNET_CIDR = ""                      # Например: "10.10.10.0/24" или "10.100.100.0/24"
GATEWAY_IP = ""                       # Например: "10.10.10.1" или "10.100.100.254"
DEFAULT_NEW_SUBNET_CIDR = "10.10.10.0/24"
DEFAULT_NEW_GATEWAY_IP = "10.10.10.1"
DNS_SERVER = "77.88.8.8"

# 3. Параметры создаваемых ВМ (если "ip": "" — вычисляется как <подсеть>.<ip_octet>)
VM_DEFAULTS = {
    "cores": 4,
    "sockets": 1,
    "memory_mb": 4096,
    "disk_size": "40G",
    "cpu_type": "x86-64-v2-AES",
}

VMS_CONFIG = {
    "mon": {
        "vmid": 100,
        "name": "mon01",
        "ip": "",
        "ip_octet": 10,
    },
    "prom": {
        "vmid": 101,
        "name": "prom01",
        "ip": "",
        "ip_octet": 11,
    },
    "app": {
        "vmid": 102,
        "name": "app01",
        "ip": "",
        "ip_octet": 12,
    },
}

# 4. Учётные записи и SSH
VM_USER = "altlinux"
VM_PASSWORD = "P@ssw0rd"
DEPLOY_KEY_PATH = "/root/.ssh/id_ed25519_deploy"
TUNNEL_HOST_ALIAS = "tunnel-mod-a"    # Алиас в ~/.ssh/config для проброса портов (ssh -N tunnel-mod-a)
PVE_JUMP_ALIAS = "pve-mod-a"          # Алиас в ~/.ssh/config для ProxyJump на Proxmox

GRAFANA_ADMIN_USER = "admin"
GRAFANA_ADMIN_PASS = "P@ssw0rd"

# 5. Названия приложения, дашборда, алертов и порты
HOTROD_CONTAINER_NAME = "hotrod"
HOTROD_IMAGE_NAME = "hotrod-app"
HOTROD_SERVICE_NAME = "hotrod"

GRAFANA_DASHBOARD_TITLE = "HotROD Application"
GRAFANA_DASHBOARD_UID = "hotrod-application"
GRAFANA_ALERT_FOLDER = "HotROD"
GRAFANA_ALERT_FOLDER_UID = "hotrod-folder"
GRAFANA_ALERT_GROUP = "hotrod-alerts"

PORTS = {
    "grafana": 3000,
    "loki": 3100,
    "tempo_http": 3200,
    "tempo_grpc": 9097,
    "mimir_http": 9009,
    "mimir_grpc": 9095,
    "otlp_grpc": 4317,
    "otlp_http": 4318,
    "prometheus": 9090,
    "alloy_http": 12345,
    "hotrod": 8080,
    "nginx": 80,
}

# 6. Логирование и зеркала ALT Linux p11
LOG_FILE_NAME = "log.txt"             # Файл лога рядом со скриптом ("" — отключить запись в файл)
LOG_APPEND = False                    # False: перезаписывать log.txt при новом запуске; True: дописывать

# Зеркала ALT Linux p11 (скрипт замеряет скорость каждого и выбирает самое быстрое;
# если текущее падает или качает медленнее MIN_MIRROR_SPEED_KBPS — переключается на следующее)
ALT_P11_MIRRORS = [
    # 3 популярных российских зеркала (+ официальный мастер)
    {"name": "yandex-ru",      "url": "https://mirror.yandex.ru/altlinux",                       "branch": "p11/branch"},
    {"name": "docker-ru",      "url": "https://mirror.docker.ru/altlinux",                       "branch": "p11/branch"},
    {"name": "truenetwork-ru", "url": "https://mirror.truenetwork.ru/altlinux",                  "branch": "p11/branch"},
    {"name": "alt-master-ru",  "url": "http://ftp.altlinux.org/pub/distributions/ALTLinux",      "branch": "p11/branch"},
    # Европейские зеркала
    {"name": "datacenter-by",  "url": "https://mirror.datacenter.by/pub/ALTLinux",               "branch": "p11/branch"},
    {"name": "ipsl-fr",        "url": "http://distrib-coffee.ipsl.jussieu.fr/pub/linux/altlinux", "branch": "p11/branch"},
]
MIN_MIRROR_SPEED_KBPS = 500           # Порог скорости (КБ/с), ниже которого переключаемся на другое зеркало
MIRROR_TEST_BYTES = 1048576           # Объём тестовой загрузки (1 МБ)
MIRROR_TEST_TIMEOUT = 8               # Таймаут проверки одного зеркала (сек)

# ==============================================================================
# КОНЕЦ БЛОКА НАСТРОЕК (подгрузка из config.json)
# ==============================================================================


def load_and_apply_config(config_path: str | None = None, grafana_pass_override: str | None = None) -> None:
    """Читает config.json (рядом со скриптом или по --config) и применяет настройки."""
    global ADDONS_ISO_NAME, ADDONS_ISO_PATHS, PREFER_ISO_ARTIFACTS
    global TEMPO_VERSION, TEMPO_RPM_URL, ISO_QCOW2_FILENAME, ISO_HOTROD_TAR_FILENAME, ISO_TEMPO_RPM_FILENAME
    global QCOW2_PATHS, HOTROD_TAR_PATHS, HOTROD_FALLBACK_IMAGE
    global PROXMOX_STORAGE, PROXMOX_BRIDGE, SEARCH_BRIDGE_NAMES
    global CREATE_SDN_IF_MISSING, CREATE_SDN_ZONE_NAME, CREATE_SDN_VNET_NAME, CREATE_SDN_SNAT
    global SUBNET_CIDR, GATEWAY_IP, DEFAULT_NEW_SUBNET_CIDR, DEFAULT_NEW_GATEWAY_IP, DNS_SERVER
    global VM_DEFAULTS, VMS_CONFIG, VM_USER, VM_PASSWORD, DEPLOY_KEY_PATH, TUNNEL_HOST_ALIAS
    global GRAFANA_ADMIN_USER, GRAFANA_ADMIN_PASS
    global HOTROD_CONTAINER_NAME, HOTROD_IMAGE_NAME, HOTROD_SERVICE_NAME
    global GRAFANA_DASHBOARD_TITLE, GRAFANA_DASHBOARD_UID, GRAFANA_ALERT_FOLDER, GRAFANA_ALERT_FOLDER_UID, GRAFANA_ALERT_GROUP
    global PORTS, LOG_FILE_NAME, LOG_APPEND, ALT_P11_MIRRORS, MIN_MIRROR_SPEED_KBPS, MIRROR_TEST_BYTES, MIRROR_TEST_TIMEOUT

    cfg_file = Path(config_path) if config_path else (Path(__file__).resolve().parent / "config.json")
    if cfg_file.is_file():
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        ADDONS_ISO_NAME = data.get("addons_iso_name", ADDONS_ISO_NAME)
        PREFER_ISO_ARTIFACTS = bool(data.get("prefer_iso_artifacts", PREFER_ISO_ARTIFACTS))
        TEMPO_VERSION = data.get("tempo_version", TEMPO_VERSION)
        TEMPO_RPM_URL = data.get("tempo_rpm_url") or (
            f"https://github.com/grafana/tempo/releases/download/v{TEMPO_VERSION}/tempo_{TEMPO_VERSION}_linux_amd64.rpm"
        )
        ISO_QCOW2_FILENAME = data.get("iso_qcow2_filename", ISO_QCOW2_FILENAME)
        ISO_HOTROD_TAR_FILENAME = data.get("iso_hotrod_tar_filename", ISO_HOTROD_TAR_FILENAME)
        ISO_TEMPO_RPM_FILENAME = data.get("iso_tempo_rpm_filename", f"tempo_{TEMPO_VERSION}_linux_amd64.rpm")

        ADDONS_ISO_PATHS = data.get(
            "addons_iso_paths",
            [f"/var/lib/vz/template/iso/{ADDONS_ISO_NAME}", f"/root/{ADDONS_ISO_NAME}"],
        )
        QCOW2_PATHS = data.get(
            "qcow2_paths",
            [f"/var/lib/vz/import/{ISO_QCOW2_FILENAME}", f"/mnt/{ISO_QCOW2_FILENAME}"],
        )
        HOTROD_TAR_PATHS = data.get(
            "hotrod_tar_paths",
            [f"/var/lib/vz/import/{ISO_HOTROD_TAR_FILENAME}"],
        )
        HOTROD_FALLBACK_IMAGE = data.get("hotrod_fallback_image", HOTROD_FALLBACK_IMAGE)

        PROXMOX_STORAGE = data.get("proxmox_storage", PROXMOX_STORAGE)
        PROXMOX_BRIDGE = data.get("proxmox_bridge", PROXMOX_BRIDGE)
        SEARCH_BRIDGE_NAMES = data.get("search_bridge_names", SEARCH_BRIDGE_NAMES)
        CREATE_SDN_IF_MISSING = bool(data.get("create_sdn_if_missing", CREATE_SDN_IF_MISSING))
        CREATE_SDN_ZONE_NAME = data.get("create_sdn_zone_name", CREATE_SDN_ZONE_NAME)
        CREATE_SDN_VNET_NAME = data.get("create_sdn_vnet_name", CREATE_SDN_VNET_NAME)
        CREATE_SDN_SNAT = bool(data.get("create_sdn_snat", CREATE_SDN_SNAT))
        SUBNET_CIDR = data.get("subnet_cidr", SUBNET_CIDR)
        GATEWAY_IP = data.get("gateway_ip", GATEWAY_IP)
        DEFAULT_NEW_SUBNET_CIDR = data.get("default_new_subnet_cidr", DEFAULT_NEW_SUBNET_CIDR)
        DEFAULT_NEW_GATEWAY_IP = data.get("default_new_gateway_ip", DEFAULT_NEW_GATEWAY_IP)
        DNS_SERVER = data.get("dns_server", DNS_SERVER)

        if isinstance(data.get("vm_defaults"), dict):
            VM_DEFAULTS = {**VM_DEFAULTS, **data["vm_defaults"]}
        if isinstance(data.get("vms"), dict):
            for role in ("mon", "prom", "app"):
                if isinstance(data["vms"].get(role), dict):
                    VMS_CONFIG[role] = {**VMS_CONFIG[role], **data["vms"][role]}

        VM_USER = data.get("vm_user", VM_USER)
        VM_PASSWORD = data.get("vm_password", VM_PASSWORD)
        DEPLOY_KEY_PATH = data.get("deploy_key_path", DEPLOY_KEY_PATH)
        TUNNEL_HOST_ALIAS = data.get("tunnel_host_alias", TUNNEL_HOST_ALIAS)
        GRAFANA_ADMIN_USER = data.get("grafana_admin_user", GRAFANA_ADMIN_USER)
        GRAFANA_ADMIN_PASS = data.get("grafana_admin_pass", GRAFANA_ADMIN_PASS)

        HOTROD_CONTAINER_NAME = data.get("hotrod_container_name", HOTROD_CONTAINER_NAME)
        HOTROD_IMAGE_NAME = data.get("hotrod_image_name", HOTROD_IMAGE_NAME)
        HOTROD_SERVICE_NAME = data.get("hotrod_service_name", HOTROD_SERVICE_NAME)
        GRAFANA_DASHBOARD_TITLE = data.get("grafana_dashboard_title", GRAFANA_DASHBOARD_TITLE)
        GRAFANA_DASHBOARD_UID = data.get("grafana_dashboard_uid", GRAFANA_DASHBOARD_UID)
        GRAFANA_ALERT_FOLDER = data.get("grafana_alert_folder", GRAFANA_ALERT_FOLDER)
        GRAFANA_ALERT_FOLDER_UID = data.get("grafana_alert_folder_uid", GRAFANA_ALERT_FOLDER_UID)
        GRAFANA_ALERT_GROUP = data.get("grafana_alert_group", GRAFANA_ALERT_GROUP)
        if isinstance(data.get("ports"), dict):
            PORTS = {**PORTS, **data["ports"]}

        LOG_FILE_NAME = data.get("log_file_name", LOG_FILE_NAME)
        LOG_APPEND = bool(data.get("log_append", LOG_APPEND))
        if isinstance(data.get("alt_p11_mirrors"), list):
            ALT_P11_MIRRORS = data["alt_p11_mirrors"]
        MIN_MIRROR_SPEED_KBPS = int(data.get("min_mirror_speed_kbps", MIN_MIRROR_SPEED_KBPS))
        MIRROR_TEST_BYTES = int(data.get("mirror_test_bytes", MIRROR_TEST_BYTES))
        MIRROR_TEST_TIMEOUT = int(data.get("mirror_test_timeout", MIRROR_TEST_TIMEOUT))
    elif config_path:
        raise FileNotFoundError(f"Файл конфигурации не найден: {cfg_file}")

    if grafana_pass_override:
        GRAFANA_ADMIN_PASS = grafana_pass_override


_LOG_FP = None


def init_log_file() -> None:
    global _LOG_FP
    if not LOG_FILE_NAME or _LOG_FP is not None:
        return
    log_path = Path(__file__).resolve().parent / LOG_FILE_NAME
    mode = "a" if LOG_APPEND else "w"
    _LOG_FP = log_path.open(mode, encoding="utf-8", buffering=1)
    _LOG_FP.write(f"=== Старт {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")


def close_log_file() -> None:
    global _LOG_FP
    if _LOG_FP is not None:
        try:
            _LOG_FP.flush()
            _LOG_FP.close()
        except OSError:
            pass
        _LOG_FP = None


def emit(line: str) -> None:
    print(line, flush=True)
    if _LOG_FP is not None:
        try:
            _LOG_FP.write(line + "\n")
            _LOG_FP.flush()
        except OSError:
            pass


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    emit(f"[{ts}] {msg}")


def run(cmd, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    if isinstance(cmd, list):
        printable = " ".join(shlex.quote(str(x)) for x in cmd)
        res = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", capture_output=capture)
    else:
        printable = cmd
        res = subprocess.run(cmd, shell=True, text=True, encoding="utf-8", errors="replace", capture_output=capture)
    if check and res.returncode != 0:
        err = res.stderr.strip() if res.stderr else ""
        out = res.stdout.strip() if res.stdout else ""
        raise RuntimeError(
            f"Ошибка команды ({res.returncode}): {printable}\nSTDOUT: {out}\nSTDERR: {err}"
        )
    return res


def run_streaming(cmd: list[str], prefix: str = "") -> int:
    """Запускает процесс и в реальном времени выводит строки в консоль и log.txt."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.rstrip("\r\n")
        if line:
            emit(f"{prefix}{line}")
    return proc.wait()


def ssh_exec(
    target: str,
    script: str,
    user: str = VM_USER,
    check: bool = True,
    key_path: str | None = DEPLOY_KEY_PATH,
    extra_opts: list[str] | None = None,
    stream: bool = False,
    prefix: str = "",
) -> subprocess.CompletedProcess:
    cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
    ]
    if key_path:
        cmd.extend(["-i", str(key_path), "-o", "IdentitiesOnly=yes"])
    if extra_opts:
        cmd.extend(extra_opts)
    cmd.extend([f"{user}@{target}", "bash -s"])

    if not stream:
        res = subprocess.run(cmd, input=script, text=True, encoding="utf-8", errors="replace", capture_output=True)
        if check and res.returncode != 0:
            raise RuntimeError(
                f"Ошибка SSH на {user}@{target} (код {res.returncode}):\n"
                f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        return res

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(script)
    proc.stdin.close()

    collected: list[str] = []
    for raw_line in proc.stdout:
        line = raw_line.rstrip("\r\n")
        collected.append(line)
        if line:
            emit(f"{prefix}{line}")
    rc = proc.wait()
    out_joined = "\n".join(collected)
    if check and rc != 0:
        raise RuntimeError(f"Ошибка SSH на {user}@{target} (код {rc}):\n{out_joined[-4000:]}")
    return subprocess.CompletedProcess(cmd, rc, stdout=out_joined, stderr="")


def scp_to(ip: str, local_path: str, remote_path: str, user: str = VM_USER) -> None:
    run([
        "scp",
        "-i", DEPLOY_KEY_PATH,
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        local_path,
        f"{user}@{ip}:{remote_path}",
    ])


def http_get_text(url: str, timeout: int = 10, auth_user: str | None = None, auth_pass: str | None = None) -> tuple[int, str]:
    headers = {}
    if auth_user is not None and auth_pass is not None:
        token = base64.b64encode(f"{auth_user}:{auth_pass}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="ignore")


def http_get_json(url: str, timeout: int = 10, auth_user: str | None = None, auth_pass: str | None = None) -> dict | list:
    _, body = http_get_text(url, timeout=timeout, auth_user=auth_user, auth_pass=auth_pass)
    return json.loads(body)


def pvesh_get_json(path: str) -> list | dict:
    res = run(["pvesh", "get", path, "--output-format", "json"], check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    return json.loads(res.stdout)


def detect_bridge_ip_info(bridge: str) -> tuple[str, str] | None:
    """Пробует определить подсеть и шлюз из /etc/pve/sdn/subnets.cfg или сетевого интерфейса."""
    subnets_cfg = Path("/etc/pve/sdn/subnets.cfg")
    if subnets_cfg.exists():
        content = subnets_cfg.read_text(encoding="utf-8", errors="ignore")
        blocks = re.split(r"\n(?=\S)", content.strip())
        for block in blocks:
            if f"vnet {bridge}" in block:
                m_sub = re.search(r"subnet:\s+\S+-(\d+\.\d+\.\d+\.\d+)-(\d+)", block)
                m_gw = re.search(r"gateway\s+(\d+\.\d+\.\d+\.\d+)", block)
                if m_sub:
                    cidr = f"{m_sub.group(1)}/{m_sub.group(2)}"
                    gw = m_gw.group(1) if m_gw else str(list(ipaddress.ip_network(cidr).hosts())[-1])
                    return cidr, gw

    res = run(["ip", "-4", "-o", "addr", "show", "dev", bridge], check=False)
    if res.returncode == 0 and res.stdout.strip():
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", res.stdout)
        if m:
            iface = ipaddress.ip_interface(m.group(1))
            return str(iface.network), str(iface.ip)

    return None


def ensure_sdn_network(
    bridge_override: str | None,
    subnet_override: str | None,
    gw_override: str | None,
) -> tuple[str, str, str]:
    """Ищет сеть из SEARCH_BRIDGE_NAMES; если не найдена — создаёт SDN зону, VNet и подсеть."""
    if bridge_override:
        candidates = list(dict.fromkeys([bridge_override] + SEARCH_BRIDGE_NAMES))
    else:
        candidates = list(dict.fromkeys([PROXMOX_BRIDGE] + SEARCH_BRIDGE_NAMES))

    zones = pvesh_get_json("/cluster/sdn/zones")
    vnets = pvesh_get_json("/cluster/sdn/vnets")
    vnet_names = {v.get("vnet"): v for v in vnets if isinstance(v, dict) and v.get("vnet")}
    zone_names = {z.get("zone") for z in zones if isinstance(z, dict) and z.get("zone")}

    target_cidr = subnet_override or SUBNET_CIDR or DEFAULT_NEW_SUBNET_CIDR
    target_gw = gw_override or GATEWAY_IP or DEFAULT_NEW_GATEWAY_IP

    # 1. Ищем среди существующих VNet или Linux-мостов
    for cand in candidates:
        if cand in vnet_names:
            subnets = pvesh_get_json(f"/cluster/sdn/vnets/{cand}/subnets")
            if subnets and isinstance(subnets, list):
                first_sub = subnets[0]
                found_cidr = first_sub.get("cidr") or target_cidr
                found_gw = first_sub.get("gateway") or target_gw
                cidr = subnet_override or SUBNET_CIDR or found_cidr
                gw = gw_override or GATEWAY_IP or found_gw
            else:
                cidr, gw = target_cidr, target_gw
                if CREATE_SDN_IF_MISSING:
                    log(f"VNet '{cand}' найден без подсети, создаю подсеть {cidr} (gw {gw})...")
                    sub_cmd = [
                        "pvesh", "create", f"/cluster/sdn/vnets/{cand}/subnets",
                        "--type", "subnet", "--subnet", cidr, "--gateway", gw,
                    ]
                    if CREATE_SDN_SNAT:
                        sub_cmd.extend(["--snat", "1"])
                    run(sub_cmd)
                    run(["pvesh", "set", "/cluster/sdn"])

            if run(["ip", "link", "show", "dev", cand], check=False).returncode != 0:
                log(f"Применение конфигурации SDN для '{cand}'...")
                run(["pvesh", "set", "/cluster/sdn"])

            log(f"Найдена существующая SDN-сеть VNet '{cand}' ({cidr}, gw {gw}).")
            return cand, cidr, gw

        if run(["ip", "link", "show", "dev", cand], check=False).returncode == 0:
            detected = detect_bridge_ip_info(cand)
            cidr = subnet_override or SUBNET_CIDR or (detected[0] if detected else DEFAULT_NEW_SUBNET_CIDR)
            gw = gw_override or GATEWAY_IP or (detected[1] if detected else DEFAULT_NEW_GATEWAY_IP)
            log(f"Найден существующий сетевой мост '{cand}' ({cidr}, gw {gw}).")
            return cand, cidr, gw

        zone_vnet = next((v.get("vnet") for v in vnets if isinstance(v, dict) and v.get("zone") == cand), None)
        if zone_vnet:
            subnets = pvesh_get_json(f"/cluster/sdn/vnets/{zone_vnet}/subnets")
            found_cidr = subnets[0].get("cidr") if subnets and isinstance(subnets, list) else target_cidr
            found_gw = subnets[0].get("gateway") if subnets and isinstance(subnets, list) else target_gw
            cidr = subnet_override or SUBNET_CIDR or found_cidr
            gw = gw_override or GATEWAY_IP or found_gw
            log(f"Найдена зона '{cand}' с VNet '{zone_vnet}' ({cidr}, gw {gw}).")
            return zone_vnet, cidr, gw

    # 2. Ничего не найдено -> создаём SDN заново
    if not CREATE_SDN_IF_MISSING:
        raise RuntimeError(
            f"Сеть не найдена (искали: {candidates}), а CREATE_SDN_IF_MISSING=False."
        )

    zone_name = CREATE_SDN_ZONE_NAME
    vnet_name = bridge_override or CREATE_SDN_VNET_NAME
    log(
        f"Сеть из {candidates} не найдена. Создаю SDN: "
        f"zone='{zone_name}' (simple), vnet='{vnet_name}', subnet={target_cidr}, gw={target_gw}, snat={CREATE_SDN_SNAT}..."
    )

    if zone_name not in zone_names:
        run(["pvesh", "create", "/cluster/sdn/zones", "--type", "simple", "--zone", zone_name, "--ipam", "pve"])

    if vnet_name not in vnet_names:
        run(["pvesh", "create", "/cluster/sdn/vnets", "--vnet", vnet_name, "--zone", zone_name])

    sub_cmd = [
        "pvesh", "create", f"/cluster/sdn/vnets/{vnet_name}/subnets",
        "--type", "subnet", "--subnet", target_cidr, "--gateway", target_gw,
    ]
    if CREATE_SDN_SNAT:
        sub_cmd.extend(["--snat", "1"])
    run(sub_cmd)

    run(["pvesh", "set", "/cluster/sdn"])

    for _ in range(15):
        if run(["ip", "link", "show", "dev", vnet_name], check=False).returncode == 0:
            return vnet_name, target_cidr, target_gw
        time.sleep(1)

    raise RuntimeError(f"SDN '{vnet_name}' создана, но интерфейс '{vnet_name}' не появился в системе.")


def resolve_network_plan(
    bridge_override: str | None,
    subnet_override: str | None,
    gw_override: str | None,
    allow_create: bool = True,
) -> tuple[str, str, str, dict[str, dict]]:
    if allow_create:
        bridge_name, subnet_cidr, gw = ensure_sdn_network(bridge_override, subnet_override, gw_override)
    else:
        bridge_name = bridge_override or PROXMOX_BRIDGE
        detected = detect_bridge_ip_info(bridge_name)
        subnet_cidr = subnet_override or SUBNET_CIDR or (detected[0] if detected else DEFAULT_NEW_SUBNET_CIDR)
        gw = gw_override or GATEWAY_IP or (detected[1] if detected else DEFAULT_NEW_GATEWAY_IP)

    net = ipaddress.ip_network(subnet_cidr, strict=False)
    prefix_octets = str(net.network_address).rsplit(".", 1)[0]

    resolved = {}
    for role, cfg in VMS_CONFIG.items():
        ip = cfg["ip"].strip() or f"{prefix_octets}.{cfg['ip_octet']}"
        resolved[role] = {
            "vmid": int(cfg["vmid"]),
            "name": cfg["name"],
            "ip": ip,
        }
    return bridge_name, subnet_cidr, gw, resolved


_SSH_PUBKEY_RE = re.compile(
    r"^(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-[a-z0-9-]+@openssh\.com)\s+[A-Za-z0-9+/=]+(?:\s+\S.*)?$"
)


def extract_ssh_pubkey(line: str) -> str | None:
    """Извлекает чистый публичный SSH-ключ из строки (отсекая комментарии, пустые строки и мусор)."""
    cleaned = line.strip()
    if not cleaned or cleaned.startswith("#"):
        return None
    m = _SSH_PUBKEY_RE.match(cleaned)
    if m:
        return m.group(0).strip()
    # Если перед ключом были SSH-опции (например, from="..." ssh-ed25519 AAAA...), пробуем найти начало типа ключа
    m_inner = re.search(
        r"(?:^|\s)((?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-[a-z0-9-]+@openssh\.com)\s+[A-Za-z0-9+/=]+(?:\s+\S.*)?)$",
        cleaned,
    )
    return m_inner.group(1).strip() if m_inner else None


def ensure_deploy_ssh_keys() -> str:
    """Создаёт ключ деплоя и собирает все публичные ключи (включая authorized_keys с PVE) для Cloud-Init."""
    key_path = Path(DEPLOY_KEY_PATH)
    key_path.parent.mkdir(mode=0o700, exist_ok=True)
    if not key_path.exists():
        log(f"Генерация ключа деплоя {key_path}...")
        run(["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "pve-deploy", "-f", str(key_path)])

    keys: list[str] = []
    seen_blobs: set[tuple[str, str]] = set()

    def _add_key(raw_line: str) -> None:
        pk = extract_ssh_pubkey(raw_line)
        if not pk:
            return
        parts = pk.split()
        if len(parts) < 2:
            return
        sig = (parts[0], parts[1])
        if sig not in seen_blobs:
            seen_blobs.add(sig)
            keys.append(pk)

    _add_key(key_path.with_suffix(".pub").read_text(encoding="utf-8", errors="ignore"))

    for extra_pub in [
        Path("/root/.ssh/id_ed25519.pub"),
        Path("/root/.ssh/id_rsa.pub"),
        Path("/root/.ssh/id_ecdsa.pub"),
        Path("/root/.ssh/authorized_keys"),
    ]:
        if extra_pub.exists():
            for line in extra_pub.read_text(encoding="utf-8", errors="ignore").splitlines():
                _add_key(line)

    return "\n".join(keys) + "\n"


def find_first_existing(paths: list[str | None]) -> str | None:
    for p in paths:
        if p and Path(p).is_file():
            return str(Path(p))
    return None


def locate_artifacts(
    iso_override: str | None,
    qcow2_override: str | None,
) -> tuple[str, str | None, str | None, bool]:
    """
    Ищет ISO (сначала рядом со скриптом, затем по ADDONS_ISO_PATHS), монтирует его
    и находит qcow2, hotrod-image.tar и (опционально) локальный rpm Tempo.
    Возвращает (qcow2_path, hotrod_tar_path, tempo_rpm_path, mounted_iso).
    """
    script_dir = Path(__file__).resolve().parent
    iso_candidates = (
        ([iso_override] if iso_override else [])
        + [
            str(script_dir / ADDONS_ISO_NAME),
            str(Path.cwd() / ADDONS_ISO_NAME),
        ]
        + ADDONS_ISO_PATHS
    )
    iso_found = find_first_existing(iso_candidates)

    mounted_iso = False
    mnt_dir = Path("/mnt/addons_auto")
    if iso_found:
        log(f"Найден ISO-образ: {iso_found}")
        mnt_dir.mkdir(parents=True, exist_ok=True)
        if run(["mountpoint", "-q", str(mnt_dir)], check=False).returncode != 0:
            run(["mount", "-o", "loop,ro", iso_found, str(mnt_dir)])
            mounted_iso = True
    else:
        log(f"ISO '{ADDONS_ISO_NAME}' не найден (проверены: {iso_candidates}).")

    iso_qcow2 = str(mnt_dir / ISO_QCOW2_FILENAME) if iso_found else None
    iso_hotrod = str(mnt_dir / ISO_HOTROD_TAR_FILENAME) if iso_found else None
    iso_tempo = str(mnt_dir / ISO_TEMPO_RPM_FILENAME) if iso_found else None

    local_qcow2 = [str(script_dir / ISO_QCOW2_FILENAME), str(Path.cwd() / ISO_QCOW2_FILENAME)] + QCOW2_PATHS
    local_hotrod = [str(script_dir / ISO_HOTROD_TAR_FILENAME), str(Path.cwd() / ISO_HOTROD_TAR_FILENAME)] + HOTROD_TAR_PATHS
    local_tempo = [str(script_dir / ISO_TEMPO_RPM_FILENAME), str(Path.cwd() / ISO_TEMPO_RPM_FILENAME)]

    if PREFER_ISO_ARTIFACTS:
        qcow2_candidates = ([qcow2_override] if qcow2_override else []) + [iso_qcow2] + local_qcow2
        hotrod_candidates = [iso_hotrod] + local_hotrod
        tempo_candidates = [iso_tempo] + local_tempo
    else:
        qcow2_candidates = ([qcow2_override] if qcow2_override else []) + local_qcow2 + [iso_qcow2]
        hotrod_candidates = local_hotrod + [iso_hotrod]
        tempo_candidates = local_tempo + [iso_tempo]

    qcow2_path = find_first_existing(qcow2_candidates)
    hotrod_tar = find_first_existing(hotrod_candidates)
    tempo_rpm = find_first_existing(tempo_candidates)

    if not qcow2_path:
        raise FileNotFoundError(
            f"Не найден образ {ISO_QCOW2_FILENAME} (проверены: {qcow2_candidates})!"
        )

    return qcow2_path, hotrod_tar, tempo_rpm, mounted_iso


def vm_exists(vmid: int) -> bool:
    return Path(f"/etc/pve/qemu-server/{vmid}.conf").exists()


def destroy_vm(vmid: int) -> None:
    if vm_exists(vmid):
        log(f"Удаление существующей ВМ {vmid}...")
        run(["qm", "stop", str(vmid)], check=False)
        time.sleep(2)
        run(["qm", "destroy", str(vmid), "--purge"])


def create_vm(
    vmid: int,
    name: str,
    ip: str,
    gw: str,
    qcow2_path: str,
    ssh_keys_file: str,
    storage: str,
    bridge: str,
    dns: str,
) -> None:
    log(f"Создание ВМ {vmid} ({name}, {ip}/24, gw {gw})...")
    run([
        "qm", "create", str(vmid),
        "--name", name,
        "--memory", str(VM_DEFAULTS["memory_mb"]),
        "--balloon", "0",
        "--cores", str(VM_DEFAULTS["cores"]),
        "--sockets", str(VM_DEFAULTS["sockets"]),
        "--cpu", VM_DEFAULTS["cpu_type"],
        "--ostype", "l26",
        "--scsihw", "virtio-scsi-single",
        "--net0", f"virtio,bridge={bridge},firewall=0",
        "--agent", "1",
    ])
    run(["qm", "importdisk", str(vmid), qcow2_path, storage])
    run(["qm", "set", str(vmid), "--scsi0", f"{storage}:vm-{vmid}-disk-0,iothread=1"])
    run(["qm", "disk", "resize", str(vmid), "scsi0", VM_DEFAULTS["disk_size"]])
    run([
        "qm", "set", str(vmid),
        "--ide2", f"{storage}:cloudinit",
        "--boot", "order=scsi0",
        "--ciuser", VM_USER,
        "--cipassword", VM_PASSWORD,
        "--ciupgrade", "0",
        "--nameserver", dns,
        "--ipconfig0", f"ip={ip}/24,gw={gw}",
        "--sshkeys", ssh_keys_file,
    ])
    run(["qm", "start", str(vmid)])


def wait_for_ssh(ip: str, name: str, timeout: int = 240) -> None:
    log(f"Ожидание SSH на {name} ({ip})...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = ssh_exec(ip, "echo ok && sudo -n true", check=False)
        if res.returncode == 0 and "ok" in res.stdout:
            ssh_exec(ip, "sudo cloud-init status --wait >/dev/null 2>&1 || true", check=False)
            log(f"ВМ {name} ({ip}) готова к настройке.")
            return
        time.sleep(4)
    raise TimeoutError(f"Не дождались SSH на {name} ({ip}) за {timeout}с")


FAST_APT_HELPER_CODE = r'''#!/usr/bin/env python3
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CFG_PATH = Path("/etc/apt/fast_mirrors_cfg.json")
RANKED_PATH = Path("/tmp/fast_mirrors_ranked.json")
MIRROR_LIST_PATH = Path("/etc/apt/sources.list.d/00-fast-mirror.list")
ARCHIVES_DIR = Path("/var/cache/apt/archives")
PARTIAL_DIR = ARCHIVES_DIR / "partial"


class SwitchMirror(Exception):
    pass


def fmt_speed(kbps: float) -> str:
    if kbps >= 1024:
        return f"{kbps / 1024:.2f} MB/s"
    return f"{kbps:.0f} KB/s"


def write_mirror_list(mirror: dict) -> None:
    url = mirror["url"].rstrip("/")
    branch = mirror["branch"].strip("/")
    lines = [
        f"# Active mirror: {mirror['name']}",
        f"rpm [p11] {url} {branch}/x86_64 classic",
        f"rpm [p11] {url} {branch}/x86_64-i586 classic",
        f"rpm [p11] {url} {branch}/noarch classic",
        "",
    ]
    sources_dir = Path("/etc/apt/sources.list.d")
    sources_dir.mkdir(parents=True, exist_ok=True)
    for f in sources_dir.glob("*.list"):
        if f != MIRROR_LIST_PATH:
            f.rename(f.with_suffix(".list.disabled"))
    MIRROR_LIST_PATH.write_text("\n".join(lines), encoding="utf-8")


def restore_original_lists() -> None:
    sources_dir = Path("/etc/apt/sources.list.d")
    if MIRROR_LIST_PATH.exists():
        MIRROR_LIST_PATH.unlink()
    for f in sources_dir.glob("*.list.disabled"):
        f.rename(f.with_suffix(".list"))


def select_mirror() -> int:
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    mirrors = cfg["mirrors"]
    test_bytes = int(cfg.get("test_bytes", 1048576))
    timeout = int(cfg.get("test_timeout", 8))

    print("Тестирую скорость зеркал ALT Linux p11...", flush=True)
    ranked = []
    for m in mirrors:
        test_url = f"{m['url'].rstrip('/')}/{m['branch'].strip('/')}/x86_64/base/pkglist.classic.xz"
        t0 = time.time()
        try:
            req = urllib.request.Request(test_url, headers={"User-Agent": "alt-fast-apt/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(test_bytes)
            dt = max(time.time() - t0, 0.001)
            kbps = (len(data) / 1024.0) / dt
            print(f"  [MIRROR] {m['name']:<12} -> {fmt_speed(kbps):>10} ({m['url']})", flush=True)
            ranked.append({**m, "kbps": round(kbps, 1)})
        except Exception as exc:
            print(f"  [MIRROR] {m['name']:<12} -> FAIL ({exc})", flush=True)

    ranked.sort(key=lambda x: x["kbps"], reverse=True)
    if not ranked:
        print("Внешние зеркала недоступны — оставляю штатные репозитории и запускаю apt-get update...", flush=True)
        RANKED_PATH.write_text("[]", encoding="utf-8")
        subprocess.run(["apt-get", "update", "-y"])
        return 0

    RANKED_PATH.write_text(json.dumps(ranked, indent=2), encoding="utf-8")
    for idx, m in enumerate(ranked):
        print(f"Выбираю зеркало #{idx + 1}: {m['name']} ({fmt_speed(m['kbps'])})", flush=True)
        write_mirror_list(m)
        res = subprocess.run(["apt-get", "update", "-y"])
        if res.returncode == 0:
            return 0
        print(f"[WARN] apt-get update не удался на зеркале {m['name']}, пробую следующее...", flush=True)

    restore_original_lists()
    subprocess.run(["apt-get", "update", "-y"])
    return 0


def download_file_with_progress(
    url: str,
    dest: Path,
    label: str,
    min_speed_kbps: float = 0,
    allow_switch: bool = False,
    overall_done_base: int = 0,
    overall_total: int = 0,
) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    PARTIAL_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = PARTIAL_DIR / dest.name if dest.parent == ARCHIVES_DIR else dest.with_suffix(dest.suffix + ".part")

    req = urllib.request.Request(url, headers={"User-Agent": "alt-fast-apt/1.0"})
    t0 = time.time()
    last_print = t0
    downloaded = 0

    with urllib.request.urlopen(req, timeout=15) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            if downloaded == 0:
                f = tmp_path.open("wb")
            f.write(chunk)
            downloaded += len(chunk)
            now = time.time()
            elapsed = max(now - t0, 0.001)
            kbps = (downloaded / 1024.0) / elapsed

            if allow_switch and elapsed > 8.0 and kbps < min_speed_kbps:
                f.close()
                raise SwitchMirror(f"скорость {fmt_speed(kbps)} ниже порога {fmt_speed(min_speed_kbps)}")

            if now - last_print >= 1.5:
                last_print = now
                pct = f"{min(100, int(downloaded * 100 / total))}%" if total > 0 else "?"
                size_info = f"{downloaded / 1048576:.1f}/{total / 1048576:.1f} MB" if total > 0 else f"{downloaded / 1048576:.1f} MB"
                overall_str = ""
                if overall_total > 0:
                    ov_pct = min(100, int((overall_done_base + downloaded) * 100 / overall_total))
                    overall_str = f" | всего {ov_pct}%"
                print(f"  {label}: {pct} ({size_info}) | {fmt_speed(kbps)}{overall_str}", flush=True)

        if downloaded > 0:
            f.close()
        else:
            tmp_path.write_bytes(b"")

    dt = max(time.time() - t0, 0.001)
    kbps = (downloaded / 1024.0) / dt
    overall_str = ""
    if overall_total > 0:
        ov_pct = min(100, int((overall_done_base + downloaded) * 100 / overall_total))
        overall_str = f" | всего {ov_pct}%"
    print(f"  {label}: 100% ({downloaded / 1048576:.1f} MB) | {fmt_speed(kbps)}{overall_str}", flush=True)
    os.replace(tmp_path, dest)
    return downloaded


def get_active_mirror_name() -> str:
    if MIRROR_LIST_PATH.exists():
        first = MIRROR_LIST_PATH.read_text(errors="ignore").splitlines()[0]
        if "Active mirror:" in first:
            return first.split("Active mirror:", 1)[1].strip()
    return ""


def parse_print_uris(pkgs: list[str]) -> tuple[int, list[tuple[str, str, int]]]:
    res = subprocess.run(
        ["apt-get", "-y", "--print-uris", "install", *pkgs],
        text=True,
        capture_output=True,
    )
    if res.returncode != 0:
        print(res.stdout, flush=True)
        print(res.stderr, flush=True)
        return res.returncode, []
    items = []
    for line in res.stdout.splitlines():
        m = re.match(r"^'([^']+)'\s+(\S+)\s+(\d+)\b", line.strip())
        if m:
            items.append((m.group(1), m.group(2), int(m.group(3))))
    return 0, items


def install_packages(pkgs: list[str]) -> int:
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {}
    min_kbps = float(cfg.get("min_speed_kbps", 500))
    ranked = json.loads(RANKED_PATH.read_text(encoding="utf-8")) if RANKED_PATH.exists() else []

    active_name = get_active_mirror_name()
    start_idx = 0
    for i, m in enumerate(ranked):
        if m["name"] == active_name:
            start_idx = i
            break

    max_attempts = max(len(ranked) - start_idx, 1)
    for attempt in range(max_attempts):
        cur_idx = start_idx + attempt
        rc, items = parse_print_uris(pkgs)
        if rc != 0:
            if cur_idx + 1 < len(ranked):
                nxt = ranked[cur_idx + 1]
                print(f"[WARN] Ошибка получения списка пакетов, переключаюсь на {nxt['name']}...", flush=True)
                write_mirror_list(nxt)
                subprocess.run(["apt-get", "update", "-y"])
                continue
            return rc

        pending = []
        for url, fname, sz in items:
            target = ARCHIVES_DIR / fname
            if target.exists() and target.stat().st_size == sz:
                continue
            pending.append((url, fname, sz))

        total_bytes = sum(sz for _, _, sz in pending)
        if pending:
            print(f"К скачиванию: {len(pending)} пакет(ов), {total_bytes / 1048576:.1f} MB", flush=True)
            done_bytes = 0
            can_switch = cur_idx + 1 < len(ranked)
            try:
                for idx, (url, fname, sz) in enumerate(pending, 1):
                    short = fname.split("_")[0]
                    got = download_file_with_progress(
                        url,
                        ARCHIVES_DIR / fname,
                        label=f"[{idx}/{len(pending)}] {short}",
                        min_speed_kbps=min_kbps,
                        allow_switch=can_switch,
                        overall_done_base=done_bytes,
                        overall_total=total_bytes,
                    )
                    done_bytes += got
            except (SwitchMirror, Exception) as exc:
                if can_switch:
                    nxt = ranked[cur_idx + 1]
                    print(f"[WARN] Проблема с текущим зеркалом ({exc}). Переключаюсь на {nxt['name']}...", flush=True)
                    write_mirror_list(nxt)
                    subprocess.run(["apt-get", "update", "-y"])
                    continue
                print(f"[WARN] Ошибка скачивания ({exc}), пробую штатный apt-get...", flush=True)
        break

    print(f"Установка пакетов: {' '.join(pkgs)}...", flush=True)
    return subprocess.run(["apt-get", "-y", "install", *pkgs]).returncode


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    cmd = sys.argv[1]
    if cmd == "select-mirror":
        return select_mirror()
    if cmd == "install":
        return install_packages(sys.argv[2:])
    if cmd == "download" and len(sys.argv) >= 4:
        download_file_with_progress(sys.argv[2], Path(sys.argv[3]), label=Path(sys.argv[3]).name)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''


def configure_base_vm(ip: str, hostname: str, hosts_entries: str, ssh_keys_content: str = "") -> None:
    """Настройка hostname, /etc/hosts, sudo, authorized_keys, жёсткого SSH и выбор быстрого зеркала ALT."""
    log(f"Базовая настройка ОС, SSH и подбор быстрого зеркала на {hostname} ({ip})...")
    hosts_b64 = base64.b64encode(hosts_entries.encode()).decode()
    ssh_keys_b64 = base64.b64encode(ssh_keys_content.encode()).decode()
    helper_b64 = base64.b64encode(FAST_APT_HELPER_CODE.encode()).decode()
    mirrors_cfg_json = json.dumps({
        "mirrors": ALT_P11_MIRRORS,
        "min_speed_kbps": MIN_MIRROR_SPEED_KBPS,
        "test_bytes": MIRROR_TEST_BYTES,
        "test_timeout": MIRROR_TEST_TIMEOUT,
    })
    mirrors_b64 = base64.b64encode(mirrors_cfg_json.encode()).decode()

    script = f"""set -euo pipefail
sudo hostnamectl set-hostname {shlex.quote(hostname)}

if [ -f /etc/cloud/cloud.cfg ]; then
    sudo sed -i 's/ - update_etc_hosts/# - update_etc_hosts/g' /etc/cloud/cloud.cfg
fi
echo {hosts_b64} | base64 -d | sudo tee /etc/hosts >/dev/null

echo '{VM_USER} ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/{VM_USER} >/dev/null
sudo chmod 0440 /etc/sudoers.d/{VM_USER}

VM_HOME=$(eval echo ~{shlex.quote(VM_USER)})
mkdir -p "$VM_HOME/.ssh"
chmod 700 "$VM_HOME/.ssh"
touch "$VM_HOME/.ssh/authorized_keys"
if [ -n "{ssh_keys_b64}" ]; then
    [ ! -s "$VM_HOME/.ssh/authorized_keys" ] || [ -z "$(tail -c1 "$VM_HOME/.ssh/authorized_keys")" ] || echo "" >> "$VM_HOME/.ssh/authorized_keys"
    echo {ssh_keys_b64} | base64 -d | while IFS= read -r kline || [ -n "$kline" ]; do
        [ -n "$kline" ] || continue
        grep -qxF "$kline" "$VM_HOME/.ssh/authorized_keys" 2>/dev/null || echo "$kline" >> "$VM_HOME/.ssh/authorized_keys"
    done
fi
chmod 600 "$VM_HOME/.ssh/authorized_keys"
chown -R {shlex.quote(VM_USER)}:{shlex.quote(VM_USER)} "$VM_HOME/.ssh"
command -v restorecon >/dev/null 2>&1 && sudo restorecon -R "$VM_HOME/.ssh" >/dev/null 2>&1 || true

SSHD_CFG="/etc/openssh/sshd_config"
[ -f "$SSHD_CFG" ] || SSHD_CFG="/etc/ssh/sshd_config"
SSHD_DIR="$(dirname "$SSHD_CFG")/sshd_config.d"
sudo mkdir -p "$SSHD_DIR"
sudo tee "$SSHD_DIR/00-hardening.conf" >/dev/null <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
EOF
for f in "$SSHD_CFG" "$SSHD_DIR"/*.conf; do
    [ -f "$f" ] || continue
    [ "$(basename "$f")" = "00-hardening.conf" ] && continue
    sudo sed -i -E 's/^[[:space:]]*#?[[:space:]]*PermitRootLogin.*/PermitRootLogin no/' "$f"
    sudo sed -i -E 's/^[[:space:]]*#?[[:space:]]*PasswordAuthentication.*/PasswordAuthentication no/' "$f"
    sudo sed -i -E 's/^[[:space:]]*#?[[:space:]]*KbdInteractiveAuthentication.*/KbdInteractiveAuthentication no/' "$f"
    sudo sed -i -E 's/^[[:space:]]*#?[[:space:]]*ChallengeResponseAuthentication.*/ChallengeResponseAuthentication no/' "$f"
    sudo sed -i -E 's/^[[:space:]]*#?[[:space:]]*PubkeyAuthentication.*/PubkeyAuthentication yes/' "$f"
done
sudo grep -q '^PermitRootLogin' "$SSHD_CFG" || echo 'PermitRootLogin no' | sudo tee -a "$SSHD_CFG" >/dev/null
sudo grep -q '^PasswordAuthentication' "$SSHD_CFG" || echo 'PasswordAuthentication no' | sudo tee -a "$SSHD_CFG" >/dev/null
sudo grep -q '^KbdInteractiveAuthentication' "$SSHD_CFG" || echo 'KbdInteractiveAuthentication no' | sudo tee -a "$SSHD_CFG" >/dev/null
sudo grep -q '^PubkeyAuthentication' "$SSHD_CFG" || echo 'PubkeyAuthentication yes' | sudo tee -a "$SSHD_CFG" >/dev/null
sudo sshd -t
sudo systemctl restart sshd

for i in $(seq 1 30); do
    if ! sudo fuser /var/lib/apt/lists/lock /var/lib/rpm/.rpm.lock >/dev/null 2>&1; then
        break
    fi
    sleep 2
done

echo {mirrors_b64} | base64 -d | sudo tee /etc/apt/fast_mirrors_cfg.json >/dev/null
echo {helper_b64} | base64 -d | sudo tee /usr/local/bin/fast_apt.py >/dev/null
sudo chmod +x /usr/local/bin/fast_apt.py
sudo python3 -u /usr/local/bin/fast_apt.py select-mirror
"""
    ssh_exec(ip, script, stream=True, prefix=f"[{hostname}] ")


def configure_mon(ip_mon: str, name_mon: str, tempo_rpm: str | None = None) -> None:
    log(f"Установка и настройка Grafana, Loki, Tempo, Mimir на {name_mon} ({ip_mon})...")
    if tempo_rpm:
        log(f"Копирование локального {tempo_rpm} на {name_mon}...")
        scp_to(ip_mon, tempo_rpm, "/tmp/tempo.rpm")
    tempo_cfg = f"""stream_over_http_enabled: true

server:
  http_listen_port: {PORTS['tempo_http']}
  grpc_listen_port: {PORTS['tempo_grpc']}

distributor:
  receivers:
    otlp:
      protocols:
        grpc:
          endpoint: "0.0.0.0:{PORTS['otlp_grpc']}"
        http:
          endpoint: "0.0.0.0:{PORTS['otlp_http']}"

storage:
  trace:
    backend: local
    wal:
      path: /data/tempo/wal
    local:
      path: /data/tempo/blocks

usage_report:
  reporting_enabled: false
"""
    mimir_cfg = f"""target: all
multitenancy_enabled: false

server:
  http_listen_port: {PORTS['mimir_http']}
  grpc_listen_port: {PORTS['mimir_grpc']}

blocks_storage:
  backend: filesystem
  filesystem:
    dir: /var/lib/mimir/data
  bucket_store:
    sync_dir: /var/lib/mimir/tsdb-sync

compactor:
  data_dir: /var/lib/mimir/compactor

ingester:
  ring:
    kvstore:
      store: inmemory
    replication_factor: 1

ruler:
  rule_path: /var/lib/mimir/rules

alertmanager:
  data_dir: /var/lib/mimir/alertmanager
"""
    datasources_yaml = f"""apiVersion: 1
datasources:
  - name: loki
    type: loki
    uid: loki
    access: proxy
    url: http://{ip_mon}:{PORTS['loki']}
    isDefault: true
    editable: true
  - name: tempo
    type: tempo
    uid: tempo
    access: proxy
    url: http://{ip_mon}:{PORTS['tempo_http']}
    isDefault: false
    editable: true
  - name: prometheus
    type: prometheus
    uid: prometheus
    access: proxy
    url: http://{ip_mon}:{PORTS['mimir_http']}/prometheus
    isDefault: false
    editable: true
"""
    tempo_b64 = base64.b64encode(tempo_cfg.encode()).decode()
    mimir_b64 = base64.b64encode(mimir_cfg.encode()).decode()
    ds_b64 = base64.b64encode(datasources_yaml.encode()).decode()

    script = f"""set -euo pipefail
if [ -x /usr/local/bin/fast_apt.py ]; then
    sudo python3 -u /usr/local/bin/fast_apt.py install vim-console bash-completion curl grafana loki mimir
else
    sudo apt-get install -y vim-console bash-completion curl grafana loki mimir
fi

if ! rpm -q tempo >/dev/null 2>&1; then
    if [ -f /tmp/tempo.rpm ]; then
        sudo rpm -i /tmp/tempo.rpm
        sudo rm -f /tmp/tempo.rpm
    elif sudo apt-get install -y tempo >/dev/null 2>&1; then
        true
    else
        if [ -x /usr/local/bin/fast_apt.py ]; then
            sudo python3 -u /usr/local/bin/fast_apt.py download {shlex.quote(TEMPO_RPM_URL)} /tmp/tempo.rpm
        else
            curl -fSL -o /tmp/tempo.rpm {shlex.quote(TEMPO_RPM_URL)}
        fi
        sudo rpm -i /tmp/tempo.rpm
        sudo rm -f /tmp/tempo.rpm
    fi
fi

sudo mkdir -p /data/tempo/wal /data/tempo/blocks /var/tempo /etc/tempo
sudo chown -R tempo:tempo /data/tempo /var/tempo || sudo chown -R tempo /data/tempo /var/tempo
echo {tempo_b64} | base64 -d | sudo tee /etc/tempo/config.yml >/dev/null

sudo mkdir -p /var/lib/mimir/{{data,tsdb-sync,compactor,rules,alertmanager}} /etc/mimir
sudo chown -R mimir:mimir /var/lib/mimir
echo {mimir_b64} | base64 -d | sudo tee /etc/mimir/config.yml >/dev/null

sudo mkdir -p /etc/grafana/provisioning/datasources
echo {ds_b64} | base64 -d | sudo tee /etc/grafana/provisioning/datasources/all.yaml >/dev/null

sudo systemctl reset-failed grafana-server.service loki.service tempo.service mimir.service 2>/dev/null || true
sudo systemctl enable --now grafana-server.service loki.service tempo.service mimir.service
sudo systemctl restart tempo.service mimir.service loki.service grafana-server.service

for i in $(seq 1 20); do
    if curl -sf http://127.0.0.1:{PORTS['grafana']}/api/health >/dev/null; then
        break
    fi
    sleep 2
done
sudo grafana-cli admin reset-admin-password {shlex.quote(GRAFANA_ADMIN_PASS)} >/dev/null

for url in http://127.0.0.1:{PORTS['loki']}/ready http://127.0.0.1:{PORTS['tempo_http']}/ready http://127.0.0.1:{PORTS['mimir_http']}/ready; do
    ok=0
    for i in $(seq 1 25); do
        if curl -sf "$url" | grep -qi ready; then
            ok=1
            break
        fi
        sleep 2
    done
    if [ "$ok" -ne 1 ]; then
        echo "Сервис не ответил ready: $url" >&2
        exit 1
    fi
done
"""
    ssh_exec(ip_mon, script, stream=True, prefix=f"[{name_mon}] ")
    log(f"{name_mon} успешно настроен (Grafana, Loki, Tempo, Mimir работают).")


def configure_prom(ip_prom: str, name_prom: str, ip_mon: str, ip_app: str) -> None:
    log(f"Установка и настройка Prometheus на {name_prom} ({ip_prom})...")
    prom_cfg = f"""global:
  scrape_interval: 15s

remote_read:
  - url: http://{ip_mon}:{PORTS['mimir_http']}/prometheus/api/v1/read
    read_recent: true

scrape_configs:
  - job_name: 'prometheus'
    scrape_interval: 5s
    static_configs:
      - targets: ['{ip_prom}:{PORTS['prometheus']}']

  - job_name: 'grafana-alloy'
    scrape_interval: 5s
    static_configs:
      - targets: ['{ip_app}:{PORTS['alloy_http']}']
"""
    prom_b64 = base64.b64encode(prom_cfg.encode()).decode()
    script = f"""set -euo pipefail
if [ -x /usr/local/bin/fast_apt.py ]; then
    sudo python3 -u /usr/local/bin/fast_apt.py install vim-console bash-completion curl prometheus
else
    sudo apt-get install -y vim-console bash-completion curl prometheus
fi

if [ -f /etc/sysconfig/prometheus ]; then
    sudo sed -i 's/localhost:9090/{ip_prom}:{PORTS['prometheus']}/g' /etc/sysconfig/prometheus
    sudo sed -i 's/127.0.0.1:9090/{ip_prom}:{PORTS['prometheus']}/g' /etc/sysconfig/prometheus
fi

echo {prom_b64} | base64 -d | sudo tee /etc/prometheus/prometheus.yml >/dev/null
sudo systemctl enable --now prometheus.service
sudo systemctl restart prometheus.service

for i in $(seq 1 15); do
    if curl -sf http://{ip_prom}:{PORTS['prometheus']}/-/ready >/dev/null && curl -sf http://{ip_prom}:{PORTS['prometheus']}/metrics -o /tmp/prom_m && grep -q '^#' /tmp/prom_m; then
        rm -f /tmp/prom_m
        exit 0
    fi
    sleep 2
done
rm -f /tmp/prom_m
echo "Prometheus не отвечает на http://{ip_prom}:{PORTS['prometheus']}/metrics" >&2
exit 1
"""
    ssh_exec(ip_prom, script, stream=True, prefix=f"[{name_prom}] ")
    log(f"{name_prom} успешно настроен.")


def configure_app(ip_app: str, name_app: str, ip_mon: str, hotrod_tar: str | None) -> None:
    log(f"Установка Docker, HotROD, Nginx и Grafana Alloy на {name_app} ({ip_app})...")

    if hotrod_tar:
        log(f"Копирование {hotrod_tar} на {name_app}...")
        scp_to(ip_app, hotrod_tar, "/tmp/hotrod-image.tar")

    dockerfile_content = f"""FROM {HOTROD_FALLBACK_IMAGE}
ENV OTEL_EXPORTER_OTLP_ENDPOINT=http://{ip_app}:{PORTS['otlp_http']}
ENV OTEL_SERVICE_NAME={HOTROD_SERVICE_NAME}
CMD ["all"]
"""
    nginx_conf = f"""server {{
    listen {PORTS['nginx']};
    server_name _;

    access_log /var/log/nginx/nginx.log;
    error_log  /var/log/nginx/nginx.error.log;

    location / {{
        proxy_pass http://127.0.0.1:{PORTS['hotrod']};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }}
}}
"""
    alloy_conf = f"""logging {{
  level  = "info"
  format = "logfmt"
}}

// === LOGS -> LOKI ===
loki.source.journal "systemd" {{
  forward_to = [loki.write.loki.receiver]
  labels     = {{ host = "{name_app}", job = "loki.source.journal.systemd" }}
}}

loki.source.file "nginx" {{
  targets = [
    {{ __path__ = "/var/log/nginx/nginx.log", job = "nginx-access", host = "{name_app}" }},
    {{ __path__ = "/var/log/nginx/nginx.error.log", job = "nginx-error", host = "{name_app}" }},
  ]
  forward_to = [loki.write.loki.receiver]
}}

discovery.docker "containers" {{
  host = "unix:///var/run/docker.sock"
}}

discovery.relabel "hotrod" {{
  targets = discovery.docker.containers.targets
  rule {{
    source_labels = ["__meta_docker_container_name"]
    regex         = "/{HOTROD_CONTAINER_NAME}"
    action        = "keep"
  }}
}}

loki.source.docker "hotrod" {{
  host       = "unix:///var/run/docker.sock"
  targets    = discovery.relabel.hotrod.output
  labels     = {{ job = "docker-hotrod", host = "{name_app}" }}
  forward_to = [loki.write.loki.receiver]
}}

loki.write "loki" {{
  endpoint {{
    url = "http://{ip_mon}:{PORTS['loki']}/loki/api/v1/push"
  }}
}}

// === METRICS -> MIMIR ===
prometheus.exporter.unix "host" {{
  disable_collectors = ["ipvs", "btrfs", "infiniband", "xfs", "zfs"]
}}

prometheus.exporter.cadvisor "containers" {{
  docker_host                 = "unix:///var/run/docker.sock"
  docker_only                 = true
  raw_cgroup_prefix_allowlist = ["/system.slice/docker-", "/docker"]
  store_container_labels      = true
}}

prometheus.scrape "node_metrics" {{
  targets         = prometheus.exporter.unix.host.targets
  scrape_interval = "15s"
  forward_to      = [prometheus.remote_write.mimir.receiver]
}}

prometheus.scrape "container_metrics" {{
  targets         = prometheus.exporter.cadvisor.containers.targets
  scrape_interval = "15s"
  forward_to      = [prometheus.remote_write.mimir.receiver]
}}

prometheus.remote_write "mimir" {{
  endpoint {{
    url                    = "http://{ip_mon}:{PORTS['mimir_http']}/api/v1/push"
    send_native_histograms = true
  }}
}}

// === TRACES -> TEMPO + SPANMETRICS -> MIMIR ===
otelcol.receiver.otlp "default" {{
  grpc {{
    endpoint = "0.0.0.0:{PORTS['otlp_grpc']}"
  }}
  http {{
    endpoint = "0.0.0.0:{PORTS['otlp_http']}"
  }}
  output {{
    traces = [otelcol.processor.batch.default.input]
  }}
}}

otelcol.processor.batch "default" {{
  output {{
    traces = [otelcol.exporter.otlp.tempo.input, otelcol.connector.spanmetrics.default.input]
  }}
}}

otelcol.connector.spanmetrics "default" {{
  aggregation_temporality = "CUMULATIVE"
  histogram {{
    unit = "ms"
    explicit {{
      buckets = ["50ms", "100ms", "250ms", "500ms", "1s", "2s", "5s", "10s"]
    }}
  }}
  metrics_flush_interval = "30s"
  namespace              = "traces_spanmetrics"
  output {{
    metrics = [otelcol.exporter.prometheus.spanmetrics.input]
  }}
}}

otelcol.exporter.prometheus "spanmetrics" {{
  forward_to = [prometheus.remote_write.mimir.receiver]
}}

otelcol.exporter.otlp "tempo" {{
  client {{
    endpoint = "{ip_mon}:{PORTS['otlp_grpc']}"
    tls {{
      insecure = true
    }}
  }}
}}
"""
    df_b64 = base64.b64encode(dockerfile_content.encode()).decode()
    nginx_b64 = base64.b64encode(nginx_conf.encode()).decode()
    alloy_b64 = base64.b64encode(alloy_conf.encode()).decode()

    script = f"""set -euo pipefail
if [ -x /usr/local/bin/fast_apt.py ]; then
    sudo python3 -u /usr/local/bin/fast_apt.py install vim-console bash-completion curl docker-engine nginx alloy
else
    sudo apt-get install -y vim-console bash-completion curl docker-engine nginx alloy
fi
sudo systemctl enable --now docker.service

if [ -f /tmp/hotrod-image.tar ]; then
    sudo docker load < /tmp/hotrod-image.tar
    rm -f /tmp/hotrod-image.tar
else
    sudo docker pull {shlex.quote(HOTROD_FALLBACK_IMAGE)}
fi

mkdir -p ~/hotrod-build
echo {df_b64} | base64 -d > ~/hotrod-build/Dockerfile
sudo docker build -t {shlex.quote(HOTROD_IMAGE_NAME)} ~/hotrod-build
sudo docker rm -f {shlex.quote(HOTROD_CONTAINER_NAME)} >/dev/null 2>&1 || true
sudo docker run -d --restart unless-stopped --name {shlex.quote(HOTROD_CONTAINER_NAME)} -p {PORTS['hotrod']}:{PORTS['hotrod']} {shlex.quote(HOTROD_IMAGE_NAME)}

echo {nginx_b64} | base64 -d | sudo tee /etc/nginx/sites-available.d/app01-proxy.conf >/dev/null
sudo ln -sf /etc/nginx/sites-available.d/app01-proxy.conf /etc/nginx/sites-enabled.d/app01-proxy.conf
sudo rm -f /etc/nginx/sites-enabled.d/default.conf 2>/dev/null || true
sudo nginx -t
sudo systemctl enable --now nginx.service
sudo systemctl restart nginx.service
sudo touch /var/log/nginx/nginx.log /var/log/nginx/nginx.error.log

sudo usermod -aG adm,systemd-journal,docker alloy || true
sudo mkdir -p /var/lib/alloy /etc/alloy /etc/systemd/system/alloy.service.d
sudo chown alloy:alloy /var/lib/alloy

echo {alloy_b64} | base64 -d | sudo tee /etc/alloy/config.alloy >/dev/null
sudo tee /etc/sysconfig/alloy >/dev/null <<'EOF'
CONFIG_FILE="/etc/alloy/config.alloy"
CUSTOM_ARGS="--server.http.listen-addr=0.0.0.0:{PORTS['alloy_http']}"
EOF
sudo tee /etc/systemd/system/alloy.service.d/override.conf >/dev/null <<'EOF'
[Service]
User=root
Group=root
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now alloy.service
sudo systemctl restart alloy.service
sleep 2
sudo systemctl is-active --quiet alloy.service

# Кратковременный триггер nginx error-лога (проверка потока nginx-error без поломки nginx)
sudo docker stop {shlex.quote(HOTROD_CONTAINER_NAME)} >/dev/null
curl -s http://127.0.0.1:{PORTS['nginx']}/ >/dev/null || true
sudo docker start {shlex.quote(HOTROD_CONTAINER_NAME)} >/dev/null
sleep 3
curl -sf http://127.0.0.1:{PORTS['nginx']}/ >/dev/null
"""
    ssh_exec(ip_app, script, stream=True, prefix=f"[{name_app}] ")
    log(f"{name_app} успешно настроен (HotROD, Nginx, Alloy + spanmetrics работают).")


def provision_grafana_dashboard_and_alerts(ip_mon: str) -> None:
    """Создаёт дашборд и правила Unified Alerting в Grafana через HTTP API."""
    log(f"Настройка дашборда '{GRAFANA_DASHBOARD_TITLE}' и алертов в Grafana ({ip_mon}:{PORTS['grafana']})...")
    base_url = f"http://{ip_mon}:{PORTS['grafana']}"
    auth = base64.b64encode(f"{GRAFANA_ADMIN_USER}:{GRAFANA_ADMIN_PASS}".encode()).decode()
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    def api_call(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            err_body = e.read().decode(errors="ignore")
            raise RuntimeError(f"Grafana API {method} {path} -> HTTP {e.code}: {err_body}")

    dashboard_payload = {
        "dashboard": {
            "id": None,
            "uid": GRAFANA_DASHBOARD_UID,
            "title": GRAFANA_DASHBOARD_TITLE,
            "timezone": "browser",
            "schemaVersion": 39,
            "refresh": "10s",
            "panels": [
                {
                    "id": 1,
                    "type": "timeseries",
                    "title": "Rate (requests/sec)",
                    "gridPos": {"h": 8, "w": 8, "x": 0, "y": 0},
                    "datasource": {"type": "prometheus", "uid": "prometheus"},
                    "targets": [
                        {
                            "refId": "A",
                            "expr": "sum(rate(traces_spanmetrics_calls_total[5m])) by (service_name)",
                            "legendFormat": "{{service_name}}",
                        }
                    ],
                },
                {
                    "id": 2,
                    "type": "timeseries",
                    "title": "Errors (per sec)",
                    "gridPos": {"h": 8, "w": 8, "x": 8, "y": 0},
                    "datasource": {"type": "prometheus", "uid": "prometheus"},
                    "targets": [
                        {
                            "refId": "A",
                            "expr": 'sum(rate(traces_spanmetrics_calls_total{status_code="STATUS_CODE_ERROR"}[5m]))',
                            "legendFormat": "errors/s",
                        }
                    ],
                },
                {
                    "id": 3,
                    "type": "timeseries",
                    "title": "Duration (p95)",
                    "gridPos": {"h": 8, "w": 8, "x": 16, "y": 0},
                    "datasource": {"type": "prometheus", "uid": "prometheus"},
                    "fieldConfig": {"defaults": {"unit": "s"}},
                    "targets": [
                        {
                            "refId": "A",
                            "expr": "histogram_quantile(0.95, sum(rate(traces_spanmetrics_duration_milliseconds_bucket[5m])) by (le, service_name)) / 1000",
                            "legendFormat": "{{service_name}}",
                        }
                    ],
                },
            ],
        },
        "overwrite": True,
    }
    api_call("POST", "/api/dashboards/db", dashboard_payload)

    _, folders = api_call("GET", "/api/folders")
    folder_uid = next((f["uid"] for f in folders if f.get("title") == GRAFANA_ALERT_FOLDER), None)
    if not folder_uid:
        _, created = api_call("POST", "/api/folders", {"uid": GRAFANA_ALERT_FOLDER_UID, "title": GRAFANA_ALERT_FOLDER})
        folder_uid = created["uid"]

    _, existing_rules = api_call("GET", "/api/v1/provisioning/alert-rules")
    for r in existing_rules:
        if r.get("title") in {"ErrorRateHigh", "LatencyHigh"} and r.get("folderUID") == folder_uid:
            api_call("DELETE", f"/api/v1/provisioning/alert-rules/{r['uid']}")

    error_rule = {
        "title": "ErrorRateHigh",
        "ruleGroup": GRAFANA_ALERT_GROUP,
        "folderUID": folder_uid,
        "noDataState": "OK",
        "execErrState": "Error",
        "for": "1m",
        "orgID": 1,
        "condition": "D",
        "data": [
            {
                "refId": "A",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": "prometheus",
                "model": {
                    "expr": 'sum(rate(traces_spanmetrics_calls_total{status_code="STATUS_CODE_ERROR"}[5m])) or vector(0)',
                    "instant": True,
                    "refId": "A",
                },
            },
            {
                "refId": "B",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": "prometheus",
                "model": {
                    "expr": "sum(rate(traces_spanmetrics_calls_total[5m]))",
                    "instant": True,
                    "refId": "B",
                },
            },
            {
                "refId": "C",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": "__expr__",
                "model": {"type": "math", "expression": "$A / $B * 100", "refId": "C"},
            },
            {
                "refId": "D",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": "__expr__",
                "model": {
                    "type": "threshold",
                    "expression": "C",
                    "conditions": [{
                        "evaluator": {"params": [5], "type": "gt"},
                        "operator": {"type": "and"},
                        "query": {"params": ["D"]},
                        "reducer": {"params": [], "type": "last"},
                        "type": "query",
                    }],
                    "refId": "D",
                },
            },
        ],
    }

    latency_rule = {
        "title": "LatencyHigh",
        "ruleGroup": GRAFANA_ALERT_GROUP,
        "folderUID": folder_uid,
        "noDataState": "OK",
        "execErrState": "Error",
        "for": "1m",
        "orgID": 1,
        "condition": "B",
        "data": [
            {
                "refId": "A",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": "prometheus",
                "model": {
                    "expr": "histogram_quantile(0.95, sum(rate(traces_spanmetrics_duration_milliseconds_bucket[5m])) by (le, service_name))",
                    "instant": True,
                    "refId": "A",
                },
            },
            {
                "refId": "B",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": "__expr__",
                "model": {
                    "type": "threshold",
                    "expression": "A",
                    "conditions": [{
                        "evaluator": {"params": [2000], "type": "gt"},
                        "operator": {"type": "and"},
                        "query": {"params": ["B"]},
                        "reducer": {"params": [], "type": "last"},
                        "type": "query",
                    }],
                    "refId": "B",
                },
            },
        ],
    }

    api_call("POST", "/api/v1/provisioning/alert-rules", error_rule)
    api_call("POST", "/api/v1/provisioning/alert-rules", latency_rule)
    log(f"Дашборд '{GRAFANA_DASHBOARD_TITLE}' и алерты созданы.")


def get_null_known_hosts() -> str:
    if os.name == "nt" and not os.environ.get("MSYSTEM"):
        return "NUL"
    return "/dev/null"


def format_ssh_identity_file(identity_file: str) -> str:
    """Форматирует путь IdentityFile так, чтобы он надёжно работал в OpenSSH на Windows и Linux."""
    p = Path(identity_file)
    try:
        home_ssh = (Path.home() / ".ssh").resolve()
        rel = p.resolve().relative_to(home_ssh)
        return f"~/.ssh/{rel.as_posix()}"
    except Exception:
        s = p.as_posix() if os.name == "nt" else str(p)
        return f'"{s}"' if " " in s else s


def update_ssh_config_block(
    cfg_path: Path,
    vms: dict[str, dict],
    identity_file: str,
    proxy_jump: str | None = None,
    tunnel_alias: str | None = None,
    tunnel_forwards: list[tuple[int, str, int]] | None = None,
) -> None:
    """Обновляет секцию алиасов (jump-хоста и туннеля проброса портов) Модуля А в указанном SSH config."""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    existing = cfg_path.read_text(encoding="utf-8", errors="ignore") if cfg_path.exists() else ""
    start_marker = "# === MODULE A HOSTS ==="
    end_marker = "# === END MODULE A HOSTS ==="

    if start_marker in existing:
        if end_marker in existing:
            before = existing.split(start_marker, 1)[0].rstrip()
            after = existing.split(end_marker, 1)[1].lstrip()
            rest = "\n\n".join(part for part in (before, after) if part)
        else:
            rest = existing.split(start_marker, 1)[0].rstrip()
    else:
        rest = existing.strip()

    # Удаляем возможные старые неуправляемые блоки Host с теми же именами, чтобы они не конфликтовали
    target_hosts = {vms[r]["name"] for r in ("mon", "prom", "app")}
    if proxy_jump:
        target_hosts.add(PVE_JUMP_ALIAS)
    if tunnel_alias:
        target_hosts.add(tunnel_alias)
    cleaned_lines: list[str] = []
    skip_block = False
    for raw in rest.splitlines():
        m_host = re.match(r"^\s*Host\s+(.+)$", raw, re.IGNORECASE)
        if m_host:
            hosts_in_line = set(m_host.group(1).split())
            skip_block = bool(hosts_in_line & target_hosts)
        elif re.match(r"^\s*Match\b", raw, re.IGNORECASE):
            skip_block = False
        if not skip_block:
            cleaned_lines.append(raw)
    rest = "\n".join(cleaned_lines).strip()

    null_kh = get_null_known_hosts()
    fmt_id = format_ssh_identity_file(identity_file)
    lines = [start_marker]

    jump_alias: str | None = None
    if proxy_jump:
        pve_user, pve_host = proxy_jump.split("@", 1) if "@" in proxy_jump else ("root", proxy_jump)
        jump_alias = PVE_JUMP_ALIAS
        lines.extend([
            f"Host {jump_alias}",
            f"    HostName {pve_host}",
            f"    User {pve_user}",
            f"    IdentityFile {fmt_id}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking no",
            f"    UserKnownHostsFile {null_kh}",
            "",
        ])

    for role in ("mon", "prom", "app"):
        v = vms[role]
        lines.extend([
            f"Host {v['name']}",
            f"    HostName {v['ip']}",
            f"    User {VM_USER}",
            f"    IdentityFile {fmt_id}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking no",
            f"    UserKnownHostsFile {null_kh}",
        ])
        if jump_alias:
            lines.append(f"    ProxyJump {jump_alias}")
        lines.append("")

    if proxy_jump and tunnel_alias and tunnel_forwards:
        pve_user, pve_host = proxy_jump.split("@", 1) if "@" in proxy_jump else ("root", proxy_jump)
        lines.extend([
            f"Host {tunnel_alias}",
            f"    HostName {pve_host}",
            f"    User {pve_user}",
            f"    IdentityFile {fmt_id}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking no",
            f"    UserKnownHostsFile {null_kh}",
            "    ServerAliveInterval 30",
        ])
        for lport, tip, rport in tunnel_forwards:
            lines.append(f"    LocalForward {lport} {tip}:{rport}")
        lines.append("")

    lines.append(end_marker)

    new_content = "\n".join(lines) + ("\n\n" + rest if rest else "") + "\n"
    cfg_path.write_text(new_content, encoding="utf-8")
    try:
        cfg_path.chmod(0o600)
    except OSError:
        pass


def update_pve_ssh_config(vms: dict[str, dict]) -> None:
    """Прописывает алиасы ВМ в /root/.ssh/config на хосте Proxmox."""
    update_ssh_config_block(Path("/root/.ssh/config"), vms, DEPLOY_KEY_PATH, proxy_jump=None)


def check_item(results: list[tuple[str, str, bool, str]], section: str, desc: str, fn) -> None:
    try:
        ok, detail = fn()
    except Exception as exc:
        ok, detail = False, f"исключение: {exc}"
    results.append((section, desc, bool(ok), detail))


def run_full_verification(vms: dict[str, dict]) -> bool:
    """Генерирует тестовый трафик и выводит подробный отчёт проверок по всем 8 заданиям Модуля А."""
    mon, prom, app = vms["mon"], vms["prom"], vms["app"]
    ip_mon, ip_prom, ip_app = mon["ip"], prom["ip"], app["ip"]

    log("Генерация тестового трафика HotROD через Nginx (Задание 7.a)...")
    traffic_ok = True
    traffic_err = ""
    for customer in ["123", "392", "731", "567"]:
        try:
            http_get_text(f"http://{ip_app}:{PORTS['nginx']}/", timeout=5)
            http_get_text(
                f"http://{ip_app}:{PORTS['nginx']}/dispatch?customer={customer}&nonse=0.{customer}",
                timeout=10,
            )
        except Exception as exc:
            traffic_ok = False
            traffic_err = str(exc)

    log("Ожидание сброса spanmetrics и скрапа (35 сек)...")
    time.sleep(35)

    results: list[tuple[str, str, bool, str]] = []

    # --- ЗАДАНИЕ 1: Подготовка виртуального стенда ---
    def chk_vms_running():
        out = run(["qm", "list"]).stdout
        missing = [
            f"{v['vmid']}({v['name']})"
            for v in (mon, prom, app)
            if not re.search(rf"^\s*{v['vmid']}\s+{re.escape(v['name'])}\s+running\b", out, re.M)
        ]
        return (not missing), ("все 3 ВМ running" if not missing else f"не running: {missing}")

    def chk_vm_specs():
        bad = []
        for v in (mon, prom, app):
            cfg = run(["qm", "config", str(v["vmid"])]).stdout
            ok_cpu = f"cores: {VM_DEFAULTS['cores']}" in cfg
            ok_mem = f"memory: {VM_DEFAULTS['memory_mb']}" in cfg
            ok_disk = f"size={VM_DEFAULTS['disk_size']}" in cfg
            if not (ok_cpu and ok_mem and ok_disk):
                bad.append(v["name"])
        return (not bad), (f"{VM_DEFAULTS['cores']} vCPU / {VM_DEFAULTS['memory_mb']} MiB / {VM_DEFAULTS['disk_size']}" if not bad else f"несовпадение на {bad}")

    def chk_mesh_ping():
        ips = [ip_mon, ip_prom, ip_app]
        failed = []
        for src in (mon, prom, app):
            peers = " ".join(p for p in ips if p != src["ip"])
            res = ssh_exec(src["ip"], f"for p in {peers}; do ping -c1 -W2 $p >/dev/null || echo FAIL:$p; done", check=False)
            if res.returncode != 0 or "FAIL:" in res.stdout:
                failed.append(f"{src['name']}->[{res.stdout.strip()}]")
        return (not failed), ("все узлы пингуют друг друга" if not failed else ", ".join(failed))

    def chk_ssh_by_name_and_sudo():
        failed = []
        for v in (mon, prom, app):
            res = ssh_exec(v["name"], "hostname && sudo -n id -un", key_path=None, check=False)
            if res.returncode != 0 or "root" not in res.stdout:
                failed.append(v["name"])
        return (not failed), (f"вход по именам и sudo NOPASSWD работают ({VM_USER})" if not failed else f"ошибка на {failed}")

    def chk_ssh_no_root():
        failed = []
        for v in (mon, prom, app):
            res = ssh_exec(v["ip"], "true", user="root", check=False)
            if res.returncode == 0:
                failed.append(v["name"])
        return (not failed), ("вход по SSH под root запрещён на всех ВМ" if not failed else f"root пустило на {failed}")

    def chk_ssh_no_password():
        failed = []
        for v in (mon, prom, app):
            r_sshd = ssh_exec(v["ip"], "sudo sshd -T | grep -E '^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication) '", check=False)
            txt = r_sshd.stdout.lower()
            if (
                "passwordauthentication no" not in txt
                or "kbdinteractiveauthentication no" not in txt
                or "permitrootlogin no" not in txt
            ):
                failed.append(v["name"])
        return (not failed), ("PasswordAuthentication no / KbdInteractiveAuthentication no / PermitRootLogin no активны" if not failed else f"не задано на {failed}")

    check_item(results, "Задание 1", "Созданы 3 ВМ (mon/prom/app) и находятся в статусе running", chk_vms_running)
    check_item(results, "Задание 1", "Характеристики ВМ соответствуют требованиям (4 CPU / 4 GB RAM / 40 GB)", chk_vm_specs)
    check_item(results, "Задание 1", "Полная IP-связность между всеми ВМ", chk_mesh_ping)
    check_item(results, "Задание 1", "SSH по ключу и именам ВМ + sudo без пароля", chk_ssh_by_name_and_sudo)
    check_item(results, "Задание 1", "Запрещён вход по SSH под root", chk_ssh_no_root)
    check_item(results, "Задание 1", "Запрещён вход по SSH по паролю", chk_ssh_no_password)

    # --- ЗАДАНИЕ 2: Prometheus на prom01 ---
    def chk_prom_native():
        r = ssh_exec(ip_prom, "rpm -q prometheus >/dev/null && systemctl is-active prometheus.service", check=False)
        return (r.returncode == 0 and "active" in r.stdout), f"service={r.stdout.strip()}"

    def chk_prom_cfg():
        r = ssh_exec(ip_prom, "sudo cat /etc/prometheus/prometheus.yml", check=False)
        txt = r.stdout
        ok = (
            "scrape_interval: 15s" in txt
            and "remote_read:" in txt
            and f":{PORTS['mimir_http']}/prometheus/api/v1/read" in txt
            and "job_name: 'prometheus'" in txt
            and "job_name: 'grafana-alloy'" in txt
            and f"{ip_app}:{PORTS['alloy_http']}" in txt
        )
        return ok, ("prometheus.yml содержит scrape_interval, 2 jobs и remote_read" if ok else "не хватает параметров в prometheus.yml")

    def chk_prom_http():
        st1, body1 = http_get_text(f"http://{ip_prom}:{PORTS['prometheus']}/-/ready")
        st2, body2 = http_get_text(f"http://{ip_prom}:{PORTS['prometheus']}/metrics")
        ok = st1 == 200 and st2 == 200 and "prometheus_" in body2
        return ok, f"ready={st1}, metrics_bytes={len(body2)}"

    check_item(results, "Задание 2", f"Prometheus установлен нативно и запущен на {prom['name']}", chk_prom_native)
    check_item(results, "Задание 2", "Настроен prometheus.yml (15s, job prometheus, job grafana-alloy, remote_read)", chk_prom_cfg)
    check_item(results, "Задание 2", f"UI :{PORTS['prometheus']} и /metrics отвечают", chk_prom_http)

    # --- ЗАДАНИЕ 3: Grafana, Loki, Tempo, Mimir на mon01 ---
    def chk_mon_services():
        r = ssh_exec(ip_mon, "for s in grafana-server loki tempo mimir; do echo -n $s:$(systemctl is-active $s) ; done", check=False)
        ok = all(f"{s}:active" in r.stdout for s in ("grafana-server", "loki", "tempo", "mimir"))
        return ok, r.stdout.strip()

    def chk_grafana_auth():
        data = http_get_json(f"http://{ip_mon}:{PORTS['grafana']}/api/org", auth_user=GRAFANA_ADMIN_USER, auth_pass=GRAFANA_ADMIN_PASS)
        return bool(data.get("id")), f"org={data.get('name')} ({GRAFANA_ADMIN_USER}/{GRAFANA_ADMIN_PASS})"

    def chk_ready(port: int, label: str):
        st, body = http_get_text(f"http://{ip_mon}:{port}/ready")
        ok = st == 200 and "ready" in body.lower()
        return ok, f"HTTP {st}: {body.strip()}"

    def chk_tempo_mimir_ports():
        r = ssh_exec(ip_mon, "sudo ss -tulpn", check=False)
        needed = [PORTS["otlp_grpc"], PORTS["otlp_http"], PORTS["mimir_http"], PORTS["mimir_grpc"]]
        missing = [p for p in needed if f":{p} " not in r.stdout and f":{p}\t" not in r.stdout]
        return (not missing), ("порты OTLP 4317/4318 и Mimir 9009/9095 слушают" if not missing else f"не слушают: {missing}")

    check_item(results, "Задание 3", f"Grafana, Loki, Tempo и Mimir установлены нативно и active на {mon['name']}", chk_mon_services)
    check_item(results, "Задание 3", f"Grafana доступна на :{PORTS['grafana']} ({GRAFANA_ADMIN_USER}/{GRAFANA_ADMIN_PASS})", chk_grafana_auth)
    check_item(results, "Задание 3", f"Loki отвечает на :{PORTS['loki']}/ready", lambda: chk_ready(PORTS["loki"], "Loki"))
    check_item(results, "Задание 3", f"Tempo отвечает на :{PORTS['tempo_http']}/ready", lambda: chk_ready(PORTS["tempo_http"], "Tempo"))
    check_item(results, "Задание 3", f"Mimir отвечает на :{PORTS['mimir_http']}/ready", lambda: chk_ready(PORTS["mimir_http"], "Mimir"))
    check_item(results, "Задание 3", "Открыты порты Tempo OTLP (4317/4318) и Mimir (9009/9095)", chk_tempo_mimir_ports)

    # --- ЗАДАНИЕ 4: Jaeger HotROD на app01 ---
    def chk_hotrod_docker():
        r = ssh_exec(ip_app, f"sudo docker inspect -f '{{{{.State.Running}}}} {{{{.Config.Image}}}}' {shlex.quote(HOTROD_CONTAINER_NAME)}", check=False)
        ok = r.returncode == 0 and r.stdout.strip().startswith("true ")
        return ok, r.stdout.strip() or r.stderr.strip()

    def chk_hotrod_http():
        st1, b1 = http_get_text(f"http://{ip_app}:{PORTS['hotrod']}/")
        st2, b2 = http_get_text(f"http://{ip_app}:{PORTS['hotrod']}/metrics")
        ok = st1 == 200 and st2 == 200 and "hotrod_" in b2
        return ok, f"UI HTTP {st1} ({len(b1)}B), /metrics hotrod_*={ 'hotrod_' in b2 }"

    check_item(results, "Задание 4", f"Docker и контейнер {HOTROD_CONTAINER_NAME} ({HOTROD_IMAGE_NAME}) запущены на {app['name']}", chk_hotrod_docker)
    check_item(results, "Задание 4", f"HotROD доступен на http://{ip_app}:{PORTS['hotrod']} и отдаёт /metrics", chk_hotrod_http)

    # --- ЗАДАНИЕ 5: Nginx reverse proxy на app01 ---
    def chk_nginx_proxy():
        r = ssh_exec(ip_app, "systemctl is-active nginx && sudo ls -s /var/log/nginx/nginx.log /var/log/nginx/nginx.error.log", check=False)
        st, body = http_get_text(f"http://{ip_app}:{PORTS['nginx']}/")
        ok = r.returncode == 0 and st == 200 and "HotROD" in body
        return ok, f"HTTP {st} через порт {PORTS['nginx']}, логи созданы"

    check_item(results, "Задание 5", f"Nginx активен, проксирует :{PORTS['nginx']} -> :{PORTS['hotrod']} и пишет логи", chk_nginx_proxy)

    # --- ЗАДАНИЕ 6: Grafana Alloy на app01 ---
    def chk_alloy_service():
        r = ssh_exec(ip_app, "systemctl is-active alloy && sudo ss -tulpn", check=False)
        needed = [PORTS["alloy_http"], PORTS["otlp_grpc"], PORTS["otlp_http"]]
        missing = [p for p in needed if f":{p} " not in r.stdout and f":{p}\t" not in r.stdout]
        ok = "active" in r.stdout and not missing
        return ok, ("alloy active, слушает 12345/4317/4318" if ok else f"проблема: missing={missing}")

    def chk_alloy_components():
        st_m, body_m = http_get_text(f"http://{ip_app}:{PORTS['alloy_http']}/metrics")
        r_val = ssh_exec(ip_app, "sudo alloy validate /etc/alloy/config.alloy", check=False)
        unhealthy_lines = [
            ln for ln in body_m.splitlines()
            if ln.startswith("alloy_component_controller_running_components") and 'health="unhealthy"' in ln and not ln.endswith(" 0")
        ]
        ok = st_m == 200 and r_val.returncode == 0 and not unhealthy_lines
        return ok, f"metrics HTTP {st_m}, config validate={r_val.returncode}, unhealthy={len(unhealthy_lines)}"

    check_item(results, "Задание 6", f"Grafana Alloy запущен на {app['name']} (порты {PORTS['alloy_http']}/4317/4318)", chk_alloy_service)
    check_item(results, "Задание 6", "Все компоненты конвейера Grafana Alloy в статусе healthy", chk_alloy_components)

    # --- ЗАДАНИЕ 7: Проверка поступления телеметрии ---
    check_item(results, "Задание 7", "Сгенерированы тестовые запросы заказа такси в HotROD", lambda: (traffic_ok, "запросы / и /dispatch выполнены" if traffic_ok else traffic_err))

    def chk_prom_targets():
        targets = http_get_json(f"http://{ip_prom}:{PORTS['prometheus']}/api/v1/targets")
        active = targets.get("data", {}).get("activeTargets", [])
        states = {t["labels"].get("job"): t.get("health") for t in active}
        ok = states.get("prometheus") == "up" and states.get("grafana-alloy") == "up"
        return ok, str(states)

    def chk_prom_metric(metric: str):
        res = http_get_json(f"http://{ip_prom}:{PORTS['prometheus']}/api/v1/query?query={metric}")
        cnt = len(res.get("data", {}).get("result", []))
        return cnt > 0, f"серий через Prometheus remote_read={cnt}"

    def chk_loki_job(job: str):
        q = urllib.parse.quote(f'{{job="{job}"}}')
        res = http_get_json(f"http://{ip_mon}:{PORTS['loki']}/loki/api/v1/query_range?query={q}&limit=5")
        streams = res.get("data", {}).get("result", [])
        return len(streams) > 0, f"потоков={len(streams)}"

    def chk_tempo_traces():
        res = http_get_json(f"http://{ip_mon}:{PORTS['tempo_http']}/api/search")
        traces = res.get("traces", [])
        return len(traces) > 0, f"найдено трейсов={len(traces)}"

    check_item(results, "Задание 7", "Prometheus Target health: prometheus=UP и grafana-alloy=UP", chk_prom_targets)
    check_item(results, "Задание 7", "Prometheus: метрика хоста node_cpu_seconds_total (через remote_read)", lambda: chk_prom_metric("node_cpu_seconds_total"))
    check_item(results, "Задание 7", "Prometheus: метрика контейнеров container_cpu_usage_seconds_total", lambda: chk_prom_metric("container_cpu_usage_seconds_total"))
    check_item(results, "Задание 7", 'Loki: {job="nginx-access"}', lambda: chk_loki_job("nginx-access"))
    check_item(results, "Задание 7", 'Loki: {job="nginx-error"}', lambda: chk_loki_job("nginx-error"))
    check_item(results, "Задание 7", 'Loki: {job="docker-hotrod"}', lambda: chk_loki_job("docker-hotrod"))
    check_item(results, "Задание 7", 'Loki: {job="loki.source.journal.systemd"}', lambda: chk_loki_job("loki.source.journal.systemd"))
    check_item(results, "Задание 7", "Tempo: трейсы поступают и ищутся через API", chk_tempo_traces)

    # --- ЗАДАНИЕ 8: Spanmetrics, дашборд и алерты ---
    def chk_mimir_metric(metric: str):
        res = http_get_json(f"http://{ip_mon}:{PORTS['mimir_http']}/prometheus/api/v1/query?query={metric}")
        cnt = len(res.get("data", {}).get("result", []))
        return cnt > 0, f"серий в Mimir={cnt}"

    def chk_grafana_datasources():
        ds = http_get_json(f"http://{ip_mon}:{PORTS['grafana']}/api/datasources", auth_user=GRAFANA_ADMIN_USER, auth_pass=GRAFANA_ADMIN_PASS)
        names = {d.get("name"): d.get("type") for d in ds}
        ok = {"loki", "tempo", "prometheus"}.issubset(names.keys())
        return ok, str(names)

    def chk_grafana_dashboard():
        db = http_get_json(f"http://{ip_mon}:{PORTS['grafana']}/api/dashboards/uid/{GRAFANA_DASHBOARD_UID}", auth_user=GRAFANA_ADMIN_USER, auth_pass=GRAFANA_ADMIN_PASS)
        panels = [p.get("title") for p in db.get("dashboard", {}).get("panels", [])]
        ok = db.get("dashboard", {}).get("title") == GRAFANA_DASHBOARD_TITLE and len(panels) >= 3
        return ok, f"title={db.get('dashboard', {}).get('title')}, panels={panels}"

    def chk_grafana_alerts():
        prov = http_get_json(f"http://{ip_mon}:{PORTS['grafana']}/api/v1/provisioning/alert-rules", auth_user=GRAFANA_ADMIN_USER, auth_pass=GRAFANA_ADMIN_PASS)
        titles = {r.get("title") for r in prov}
        runtime = http_get_json(f"http://{ip_mon}:{PORTS['grafana']}/api/prometheus/grafana/api/v1/rules", auth_user=GRAFANA_ADMIN_USER, auth_pass=GRAFANA_ADMIN_PASS)
        groups = runtime.get("data", {}).get("groups", [])
        health_map = {
            r.get("name"): r.get("health")
            for g in groups
            for r in g.get("rules", [])
        }
        ok = {"ErrorRateHigh", "LatencyHigh"}.issubset(titles) and all(v != "error" for v in health_map.values())
        return ok, f"rules={sorted(titles)}, runtime_health={health_map}"

    check_item(results, "Задание 8", "Mimir: traces_spanmetrics_calls_total (spanmetrics)", lambda: chk_mimir_metric("traces_spanmetrics_calls_total"))
    check_item(results, "Задание 8", "Mimir: traces_spanmetrics_duration_milliseconds_bucket (spanmetrics)", lambda: chk_mimir_metric("traces_spanmetrics_duration_milliseconds_bucket"))
    check_item(results, "Задание 8", "Grafana Data Sources: loki, tempo, prometheus (Mimir)", chk_grafana_datasources)
    check_item(results, "Задание 8", f"Grafana дашборд '{GRAFANA_DASHBOARD_TITLE}' (Rate, Errors, Duration p95)", chk_grafana_dashboard)
    check_item(results, "Задание 8", "Grafana Unified Alerting: ErrorRateHigh (>5%) и LatencyHigh (p95>2s)", chk_grafana_alerts)

    # --- ПЕЧАТЬ ОТЧЁТА ---
    emit("\n" + "=" * 76)
    emit("ПРОВЕРКА ВЫПОЛНЕНИЯ ЗАДАНИЙ МОДУЛЯ А")
    emit("=" * 76)

    current_sec = None
    passed = 0
    for sec, desc, ok, detail in results:
        if sec != current_sec:
            current_sec = sec
            emit(f"\n[{sec}]")
        mark = "OK  " if ok else "FAIL"
        if ok:
            passed += 1
        emit(f"  [{mark}] {desc} -> {detail}")

    total = len(results)
    emit("\n" + "-" * 76)
    emit(f"Итого пройдено проверок: {passed}/{total}")
    emit("-" * 76)
    emit("Точки входа:")
    emit(f"  HotROD (Nginx): http://{ip_app}:{PORTS['nginx']}  (и напрямую :{PORTS['hotrod']})")
    emit(f"  Grafana Alloy:  http://{ip_app}:{PORTS['alloy_http']}")
    emit(f"  Prometheus:     http://{ip_prom}:{PORTS['prometheus']}")
    emit(f"  Grafana:        http://{ip_mon}:{PORTS['grafana']}  ({GRAFANA_ADMIN_USER} / {GRAFANA_ADMIN_PASS})")
    emit(f"  Loki / Tempo / Mimir: :{PORTS['loki']} / :{PORTS['tempo_http']} / :{PORTS['mimir_http']} на {ip_mon}")
    emit("=" * 76 + "\n")

    return passed == total


def _is_ssh_key_unencrypted(priv: Path) -> bool:
    """Проверяет, что приватный SSH-ключ не защищён парольной фразой."""
    try:
        res = subprocess.run(
            ["ssh-keygen", "-y", "-P", "", "-f", str(priv)],
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
        return res.returncode == 0
    except OSError:
        return False


def _fix_windows_key_permissions(priv: Path) -> None:
    """На Windows ограничивает ACL приватного ключа только текущим пользователем, SYSTEM и Administrators."""
    if os.name != "nt":
        return
    try:
        who = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
        user_sid = ""
        if who.returncode == 0 and "," in who.stdout:
            user_sid = who.stdout.strip().splitlines()[0].split(",")[-1].strip().strip('"')
        grants = ["*S-1-5-18:F", "*S-1-5-32-544:F"]
        if user_sid.startswith("S-1-"):
            grants.append(f"*{user_sid}:F")
        else:
            user_name = os.environ.get("USERNAME", "")
            if user_name:
                grants.append(f"{user_name}:F")
        cmd = ["icacls", str(priv), "/inheritance:r"]
        for g in grants:
            cmd.extend(["/grant:r", g])
        subprocess.run(cmd, capture_output=True, text=True)
    except OSError:
        pass


def _test_pve_key_auth(priv: Path, pve_target: str, ssh_common: list[str]) -> tuple[bool, str]:
    """Проверяет беспарольный вход на Proxmox по конкретному ключу (и при необходимости чинит ACL на Windows)."""
    cmd = [
        "ssh", "-i", str(priv), "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        *ssh_common, pve_target, "echo PVE_OK",
    ]
    chk = subprocess.run(cmd, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", capture_output=True)
    if chk.returncode == 0 and "PVE_OK" in chk.stdout:
        return True, ""
    err = (chk.stderr or "") + "\n" + (chk.stdout or "")
    if os.name == "nt" and any(m in err.lower() for m in ("too open", "bad permissions", "ignored")):
        log(f"Исправляю права доступа (ACL) на SSH-ключ {priv} для Windows OpenSSH...")
        _fix_windows_key_permissions(priv)
        chk2 = subprocess.run(cmd, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", capture_output=True)
        if chk2.returncode == 0 and "PVE_OK" in chk2.stdout:
            return True, ""
        err = (chk2.stderr or "") + "\n" + (chk2.stdout or "")
    return False, err.strip()


def select_workstation_ssh_key(pve_target: str, ssh_common: list[str]) -> tuple[Path, str, bool]:
    """
    Подбирает рабочий беспарольный SSH-ключ на рабочей станции:
    1. Сначала ищет среди уже имеющихся беспарольных ключей тот, который уже авторизован на Proxmox.
    2. Если ни один не авторизован — берёт существующий беспарольный ключ или создаёт новый без passphrase.
    Возвращает (private_key_path, public_key_text, already_authorized_on_pve).
    """
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            ssh_dir.chmod(0o700)
        except OSError:
            pass

    preferred_names = ["id_ed25519_mod_a", "id_ed25519", "id_rsa", "id_ecdsa"]
    seen_paths: set[Path] = set()
    candidates: list[tuple[Path, str]] = []

    def _consider(priv: Path) -> None:
        pub = priv.with_name(priv.name + ".pub")
        rp = priv.resolve()
        if rp in seen_paths or not priv.is_file() or not pub.is_file():
            return
        seen_paths.add(rp)
        pub_txt = extract_ssh_pubkey(pub.read_text(encoding="utf-8", errors="ignore"))
        if pub_txt:
            candidates.append((priv, pub_txt))

    for name in preferred_names:
        _consider(ssh_dir / name)
    for pub_file in sorted(ssh_dir.glob("*.pub")):
        _consider(pub_file.with_suffix(""))

    unencrypted: list[tuple[Path, str]] = [
        (priv, pub_txt) for priv, pub_txt in candidates if _is_ssh_key_unencrypted(priv)
    ]

    # 1. Проверяем, не подходит ли какой-то из существующих ключей уже сейчас (без ввода пароля)
    for priv, pub_txt in unencrypted:
        ok, _ = _test_pve_key_auth(priv, pve_target, ssh_common)
        if ok:
            return priv, pub_txt, True

    # 2. Ни один существующий ключ не подошёл — выбираем лучший беспарольный или создаём новый
    if unencrypted:
        # Предпочитаем стандартный id_ed25519 / id_rsa, если он есть среди беспарольных
        for pref in ("id_ed25519", "id_rsa", "id_ed25519_mod_a"):
            for priv, pub_txt in unencrypted:
                if priv.name == pref:
                    return priv, pub_txt, False
        return unencrypted[0][0], unencrypted[0][1], False

    new_name = "id_ed25519_mod_a" if (ssh_dir / "id_ed25519").exists() else "id_ed25519"
    priv = ssh_dir / new_name
    if new_name == "id_ed25519_mod_a" and candidates:
        log(
            f"Существующие ключи в {ssh_dir} защищены passphrase — создаю отдельный беспарольный ключ {priv}, "
            "чтобы SSH к ВМ не запрашивал пароль/фразу..."
        )
    else:
        log(f"Генерация SSH-ключа на рабочей станции: {priv}...")
    run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv)])
    _fix_windows_key_permissions(priv)
    pub_txt = extract_ssh_pubkey(priv.with_suffix(".pub").read_text(encoding="utf-8", errors="ignore"))
    if not pub_txt:
        raise RuntimeError(f"Не удалось прочитать публичный ключ {priv.with_suffix('.pub')}")
    return priv, pub_txt, False


def detect_workstation_network(pve_target: str, vm_subnet: str, ip_mon: str) -> dict:
    """Определяет локальную сеть/интерфейс рабочей станции (ALT Linux и Windows) и сравнение с сетью ВМ."""
    pve_host = pve_target.split("@", 1)[-1]
    active_ip = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((pve_host, 22))
        active_ip = s.getsockname()[0]
        s.close()
    except OSError:
        pass

    ifaces: list[tuple[str, ipaddress.IPv4Interface]] = []
    if os.name == "nt":
        ps_cmd = (
            "Get-NetIPAddress -AddressFamily IPv4 | "
            "Where-Object {$_.IPAddress -ne '127.0.0.1'} | "
            "Select-Object InterfaceAlias,IPAddress,PrefixLength | ConvertTo-Json -Compress"
        )
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], text=True, capture_output=True)
        if res.returncode == 0 and res.stdout.strip():
            try:
                raw = json.loads(res.stdout)
                items = raw if isinstance(raw, list) else [raw]
                for it in items:
                    if it.get("IPAddress") and it.get("PrefixLength") is not None:
                        ifc = ipaddress.ip_interface(f"{it['IPAddress']}/{it['PrefixLength']}")
                        ifaces.append((str(it.get("InterfaceAlias", "eth")), ifc))
            except Exception:
                pass
    else:
        res = subprocess.run(["ip", "-4", "-o", "addr", "show"], text=True, capture_output=True)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                m = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", line)
                if m and not m.group(2).startswith("127."):
                    ifaces.append((m.group(1), ipaddress.ip_interface(m.group(2))))

    active_iface = None
    for name, ifc in ifaces:
        if active_ip and str(ifc.ip) == active_ip:
            active_iface = (name, ifc)
            break

    vm_net = ipaddress.ip_network(vm_subnet, strict=False)
    same_subnet_matches = [(n, ifc) for n, ifc in ifaces if ifc.ip in vm_net]

    route_via = ""
    if os.name != "nt":
        r_rt = subprocess.run(["ip", "-4", "route", "get", ip_mon], text=True, capture_output=True)
        if r_rt.returncode == 0 and r_rt.stdout.strip():
            route_via = r_rt.stdout.strip().splitlines()[0]

    return {
        "active_ip": active_ip,
        "active_iface": active_iface,
        "ifaces": ifaces,
        "same_subnet": bool(same_subnet_matches),
        "same_subnet_matches": same_subnet_matches,
        "route_via": route_via,
    }


def run_workstation_mode(args) -> int:
    """Запускается на компьютере участника (ALT Linux / Windows) и полностью оркестрирует Proxmox по SSH."""
    pve_target = args.pve if "@" in args.pve else f"root@{args.pve}"
    null_kh = get_null_known_hosts()
    ssh_common = ["-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={null_kh}"]
    priv_key, pub_key, already_authorized = select_workstation_ssh_key(pve_target, ssh_common)
    log(f"Использую SSH-ключ рабочей станции: {priv_key}")
    ssh_id_opts = ["-i", str(priv_key), "-o", "IdentitiesOnly=yes", *ssh_common]

    # 1. Проверяем/добавляем наш публичный ключ на Proxmox
    if not already_authorized:
        log(f"Ключ ещё не добавлен на {pve_target}. Введите пароль от Proxmox один раз:")
        pub_b64 = base64.b64encode((pub_key + "\n").encode("utf-8")).decode("ascii")
        setup_key_cmd = (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            "touch ~/.ssh/authorized_keys && "
            "[ ! -s ~/.ssh/authorized_keys ] || [ -z \"$(tail -c1 ~/.ssh/authorized_keys)\" ] || printf '\\n' >> ~/.ssh/authorized_keys && "
            f"PUB=$(printf '%s' {shlex.quote(pub_b64)} | base64 -d | tr -d '\\r\\n') && "
            "(grep -qxF \"$PUB\" ~/.ssh/authorized_keys 2>/dev/null || printf '%s\\n' \"$PUB\" >> ~/.ssh/authorized_keys) && "
            "chmod 600 ~/.ssh/authorized_keys"
        )
        res_add = subprocess.run(["ssh", *ssh_common, pve_target, setup_key_cmd])
        if res_add.returncode != 0:
            raise RuntimeError(f"Не удалось добавить SSH-ключ на {pve_target}")
        ok_after, err_after = _test_pve_key_auth(priv_key, pve_target, ssh_common)
        if not ok_after:
            raise RuntimeError(
                f"Ключ добавлен на {pve_target}, но вход по ключу всё равно не работает:\n{err_after}"
            )

    # 2. Если на Proxmox нет ни addons.iso, ни qcow2, а рядом со скриптом лежит ISO — загружаем
    script_path = Path(__file__).resolve()
    remote_script = f"/root/{script_path.name}"
    local_iso = script_path.parent / ADDONS_ISO_NAME
    has_artifacts = subprocess.run(
        [
            "ssh", *ssh_id_opts, "-o", "BatchMode=yes",
            pve_target,
            f"test -f /var/lib/vz/template/iso/{shlex.quote(ADDONS_ISO_NAME)} "
            f"-o -f /root/{shlex.quote(ADDONS_ISO_NAME)} "
            f"-o -f /var/lib/vz/import/{shlex.quote(ISO_QCOW2_FILENAME)}",
        ],
        capture_output=True,
    )
    if has_artifacts.returncode != 0 and local_iso.is_file():
        log(f"На Proxmox не найден ISO/qcow2 — загружаю {local_iso.name} -> {pve_target}:/root/{ADDONS_ISO_NAME}...")
        iso_res = subprocess.run(["scp", *ssh_id_opts, str(local_iso), f"{pve_target}:/root/{ADDONS_ISO_NAME}"])
        if iso_res.returncode != 0:
            raise RuntimeError("Не удалось загрузить ISO на Proxmox")

    # 3. Копируем скрипт и config.json на Proxmox и запускаем развёртывание
    cfg_src = Path(args.config) if args.config else (script_path.parent / "config.json")
    if cfg_src.is_file():
        log(f"Загрузка {cfg_src.name} на {pve_target}:/root/config.json...")
        run(["scp", *ssh_id_opts, str(cfg_src), f"{pve_target}:/root/config.json"])

    log(f"Загрузка {script_path.name} на {pve_target}:{remote_script}...")
    run(["scp", *ssh_id_opts, str(script_path), f"{pve_target}:{remote_script}"])

    forward_args: list[str] = []
    if args.storage:
        forward_args.extend(["--storage", args.storage])
    if args.bridge:
        forward_args.extend(["--bridge", args.bridge])
    if args.subnet:
        forward_args.extend(["--subnet", args.subnet])
    if args.gw:
        forward_args.extend(["--gw", args.gw])
    if args.dns:
        forward_args.extend(["--dns", args.dns])
    if args.iso:
        forward_args.extend(["--iso", args.iso])
    if args.qcow2:
        forward_args.extend(["--qcow2", args.qcow2])
    if args.grafana_pass:
        forward_args.extend(["--grafana-pass", args.grafana_pass])
    if args.keep_existing:
        forward_args.append("--keep-existing")
    if args.from_step != "all":
        forward_args.extend(["--from-step", args.from_step])

    remote_cmd = f"python3 -u {shlex.quote(remote_script)} " + " ".join(shlex.quote(a) for a in forward_args)
    log(f"Запуск развёртывания на {pve_target}...")
    deploy_rc = run_streaming(["ssh", *ssh_id_opts, pve_target, remote_cmd])

    # 4. Получаем реальную сетевую карту ВМ, определяем сеть ПК и настраиваем ~/.ssh/config
    plan_cmd = f"python3 {shlex.quote(remote_script)} --print-plan-json " + " ".join(
        shlex.quote(a) for a in forward_args if a not in ("--keep-existing",)
    )
    plan_proc = subprocess.run(
        ["ssh", *ssh_id_opts, "-o", "BatchMode=yes", pve_target, plan_cmd],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if plan_proc.returncode != 0 or not plan_proc.stdout.strip():
        log("Не удалось получить план сети с Proxmox для настройки ~/.ssh/config.")
        return deploy_rc

    plan = json.loads(plan_proc.stdout.strip().splitlines()[-1])
    vms = plan["vms"]
    ip_mon, ip_prom, ip_app = vms["mon"]["ip"], vms["prom"]["ip"], vms["app"]["ip"]

    net_info = detect_workstation_network(pve_target, plan["subnet"], ip_mon)
    if net_info["active_iface"]:
        if_name, if_cidr = net_info["active_iface"]
        pc_net_desc = f"{if_cidr} (интерфейс {if_name}, подсеть {if_cidr.network})"
    elif net_info["active_ip"]:
        pc_net_desc = f"IP {net_info['active_ip']}"
    else:
        pc_net_desc = "не определена"

    # Проверяем реальный прямой SSH (не просто TCP socket, который может перехватить TUN/VPN-туннель)
    direct_chk = subprocess.run(
        [
            "ssh", *ssh_id_opts, "-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
            f"{VM_USER}@{ip_mon}", "echo DIRECT_OK",
        ],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    direct_route = (direct_chk.returncode == 0 and "DIRECT_OK" in direct_chk.stdout)

    tunnel_forwards = [
        (PORTS["grafana"], ip_mon, PORTS["grafana"]),
        (PORTS["loki"], ip_mon, PORTS["loki"]),
        (PORTS["tempo_http"], ip_mon, PORTS["tempo_http"]),
        (PORTS["mimir_http"], ip_mon, PORTS["mimir_http"]),
        (PORTS["prometheus"], ip_prom, PORTS["prometheus"]),
        (8080, ip_app, PORTS["nginx"]),
        (PORTS["alloy_http"], ip_app, PORTS["alloy_http"]),
    ]

    proxy_jump = None if direct_route else pve_target
    ws_ssh_cfg = Path.home() / ".ssh" / "config"
    update_ssh_config_block(
        ws_ssh_cfg,
        vms,
        str(priv_key),
        proxy_jump=proxy_jump,
        tunnel_alias=None if direct_route else TUNNEL_HOST_ALIAS,
        tunnel_forwards=None if direct_route else tunnel_forwards,
    )

    if net_info["same_subnet"]:
        route_reason = "ПК находится в одной подсети с ВМ"
    elif direct_route:
        route_reason = f"ПК в другой сети, но есть прямой маршрут к {plan['subnet']}"
    else:
        route_reason = f"ПК в другой сети ({pc_net_desc}), прямого маршрута до {plan['subnet']} нет"

    log(f"Сеть ПК: {pc_net_desc} | Сеть ВМ: {plan['subnet']} -> {route_reason}.")
    log(
        f"Настроен {ws_ssh_cfg} на рабочей станции "
        f"({'прямой доступ' if direct_route else f'ProxyJump {PVE_JUMP_ALIAS} ({pve_target}) + алиас туннеля {TUNNEL_HOST_ALIAS}'})."
    )

    # 5. Проверяем доступ с самой рабочей станции
    emit("\n=== ПРОВЕРКА С РАБОЧЕЙ СТАНЦИИ ===")
    ws_ok = True
    for role in ("mon", "prom", "app"):
        v = vms[role]
        res = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", v["name"], "hostname && sudo -n id -un"],
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
        ok = res.returncode == 0 and "root" in res.stdout
        if not ok:
            ws_ok = False
        detail = ""
        if not ok:
            err_txt = (res.stderr or res.stdout or "").strip().splitlines()
            if err_txt:
                detail = f" -> {' | '.join(err_txt[-2:])}"
        emit(f"  [{'OK  ' if ok else 'FAIL'}] ssh {v['name']} (без указания user/IP + sudo NOPASSWD){detail}")

    if direct_route:
        for label, url in [
            ("HotROD (Nginx)", f"http://{ip_app}:{PORTS['nginx']}/"),
            ("Prometheus", f"http://{ip_prom}:{PORTS['prometheus']}/-/ready"),
            ("Grafana", f"http://{ip_mon}:{PORTS['grafana']}/api/health"),
            ("Grafana Alloy", f"http://{ip_app}:{PORTS['alloy_http']}/"),
        ]:
            try:
                st, _ = http_get_text(url, timeout=5)
                emit(f"  [OK  ] Веб-доступ {label}: {url} (HTTP {st})")
            except Exception as exc:
                ws_ok = False
                emit(f"  [FAIL] Веб-доступ {label}: {url} -> {exc}")
    else:
        l_flags = " ".join(f"-L {lp}:{tip}:{rp}" for lp, tip, rp in tunnel_forwards)
        emit(
            f"  [INFO] Проброс портов записан в {ws_ssh_cfg} (Host {TUNNEL_HOST_ALIAS}).\n"
            f"         Быстрый запуск туннеля для браузера (ALT Linux / Windows — не нажимай Ctrl+Z, оставь окно открытым):\n"
            f"           ssh -N {TUNNEL_HOST_ALIAS}\n"
            f"         В Linux / WSL можно сразу в фоне (чтобы не занимать консоль):\n"
            f"           ssh -fN {TUNNEL_HOST_ALIAS}\n"
            f"         Либо полная команда без конфига:\n"
            f"           ssh -N {l_flags} {pve_target}\n"
            f"         После запуска туннеля открывай в браузере:\n"
            f"           Grafana:    http://localhost:{PORTS['grafana']} ({GRAFANA_ADMIN_USER} / {GRAFANA_ADMIN_PASS})\n"
            f"           Prometheus: http://localhost:{PORTS['prometheus']}\n"
            f"           HotROD:     http://localhost:8080\n"
            f"           Alloy:      http://localhost:{PORTS['alloy_http']}"
        )

    if deploy_rc != 0:
        return deploy_rc
    return 0 if ws_ok else 2


def main() -> int:
    load_and_apply_config(None, None)
    parser = argparse.ArgumentParser(description="Полное авторазвёртывание стенда Модуля А на Proxmox VE")
    parser.add_argument("--config", default=None, help="Путь до JSON-файла настроек (по умолчанию config.json рядом со скриптом)")
    parser.add_argument("--pve", default=None, help="Запуск с рабочей станции: SSH-адрес Proxmox (например root@10.0.70.236)")
    parser.add_argument("--print-plan-json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--storage", default=None, help=f"Хранилище Proxmox (по умолчанию из config: {PROXMOX_STORAGE})")
    parser.add_argument("--bridge", default=None, help=f"Переопределить имя VNet/моста (по умолчанию поиск в {SEARCH_BRIDGE_NAMES})")
    parser.add_argument("--subnet", default=None, help="Переопределить подсеть CIDR (например 10.100.100.0/24)")
    parser.add_argument("--gw", default=None, help="Переопределить шлюз")
    parser.add_argument("--dns", default=None, help=f"DNS сервер (по умолчанию из config: {DNS_SERVER})")
    parser.add_argument("--grafana-pass", default=None, help="Пароль admin в Grafana (переопределяет config.json)")
    parser.add_argument("--iso", default=None, help=f"Переопределить путь до ISO (по умолчанию ищет {ADDONS_ISO_NAME} рядом со скриптом)")
    parser.add_argument("--qcow2", default=None, help="Путь до alt-p11-cloud-x86_64.qcow2")
    parser.add_argument("--keep-existing", action="store_true", help="Не удалять существующие ВМ")
    parser.add_argument(
        "--from-step",
        default="all",
        choices=["all", "vms", "base", "mon", "prom", "app", "grafana", "verify"],
        help="С какого этапа начать (удобно с --keep-existing)",
    )
    args = parser.parse_args()
    load_and_apply_config(args.config, args.grafana_pass)
    if not args.print_plan_json:
        init_log_file()
    try:
        return _dispatch_main(args)
    except Exception:
        emit(traceback.format_exc().rstrip())
        return 1
    finally:
        close_log_file()


def _dispatch_main(args) -> int:
    if args.pve:
        return run_workstation_mode(args)

    if getattr(os, "geteuid", lambda: -1)() != 0:
        emit("Запустите скрипт от root на хосте Proxmox (или укажите --pve root@<IP_Proxmox> с рабочей станции)!")
        return 1

    steps_order = ["all", "vms", "base", "mon", "prom", "app", "grafana", "verify"]
    start_idx = steps_order.index(args.from_step)

    bridge_name, subnet_cidr, gw, vms = resolve_network_plan(
        args.bridge,
        args.subnet,
        args.gw,
        allow_create=(not args.print_plan_json and start_idx <= steps_order.index("vms")),
    )
    if args.print_plan_json:
        print(json.dumps({"bridge": bridge_name, "subnet": subnet_cidr, "gw": gw, "vms": vms}))
        return 0
    mon, prom, app = vms["mon"], vms["prom"], vms["app"]

    log(f"Параметры сети: bridge={bridge_name}, subnet={subnet_cidr}, gw={gw}")
    log(
        f"Узлы: {mon['name']}={mon['ip']} ({mon['vmid']}), "
        f"{prom['name']}={prom['ip']} ({prom['vmid']}), "
        f"{app['name']}={app['ip']} ({app['vmid']})"
    )

    mounted_iso = False
    ssh_keys_file = None

    try:
        if start_idx <= steps_order.index("app"):
            qcow2_path, hotrod_tar, tempo_rpm, mounted_iso = locate_artifacts(args.iso, args.qcow2)
            log(
                f"Образ ОС: {qcow2_path}; "
                f"HotROD tar: {hotrod_tar or f'pull {HOTROD_FALLBACK_IMAGE}'}; "
                f"Tempo RPM: {tempo_rpm or 'repo/GitHub'}"
            )
        else:
            qcow2_path, hotrod_tar, tempo_rpm = "", None, None

        ssh_keys_content = ensure_deploy_ssh_keys() if start_idx <= steps_order.index("base") else ""

        if start_idx <= steps_order.index("vms"):
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix="pve_sshkeys_") as tf:
                tf.write(ssh_keys_content)
                ssh_keys_file = tf.name

            if not args.keep_existing:
                for role in ("mon", "prom", "app"):
                    destroy_vm(vms[role]["vmid"])

            for role in ("mon", "prom", "app"):
                v = vms[role]
                if not vm_exists(v["vmid"]):
                    create_vm(
                        v["vmid"], v["name"], v["ip"], gw,
                        qcow2_path, ssh_keys_file,
                        args.storage or PROXMOX_STORAGE,
                        bridge_name,
                        args.dns or DNS_SERVER,
                    )

            for role in ("mon", "prom", "app"):
                v = vms[role]
                wait_for_ssh(v["ip"], v["name"])

        if start_idx <= steps_order.index("base"):
            hosts_entries = (
                "127.0.0.1 localhost.localdomain localhost\n"
                f"{mon['ip']} {mon['name']}\n"
                f"{prom['ip']} {prom['name']}\n"
                f"{app['ip']} {app['name']}\n"
            )
            for role in ("mon", "prom", "app"):
                v = vms[role]
                configure_base_vm(v["ip"], v["name"], hosts_entries, ssh_keys_content)

        if start_idx <= steps_order.index("mon"):
            configure_mon(mon["ip"], mon["name"], tempo_rpm)
        if start_idx <= steps_order.index("prom"):
            configure_prom(prom["ip"], prom["name"], mon["ip"], app["ip"])
        if start_idx <= steps_order.index("app"):
            configure_app(app["ip"], app["name"], mon["ip"], hotrod_tar)
        if start_idx <= steps_order.index("grafana"):
            provision_grafana_dashboard_and_alerts(mon["ip"])
        if start_idx <= steps_order.index("verify"):
            update_pve_ssh_config(vms)
            all_ok = run_full_verification(vms)
            if not all_ok:
                return 2

    finally:
        if ssh_keys_file:
            Path(ssh_keys_file).unlink(missing_ok=True)
        if mounted_iso:
            run(["umount", "/mnt/addons_auto"], check=False)

    return 0


if __name__ == "__main__":
    sys.exit(main())
