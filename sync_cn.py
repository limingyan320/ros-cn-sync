from paramiko.client import SSHClient
from typing import Dict, Iterator, List, Any, Tuple
from urllib.request import urlopen
from ipaddress import IPv4Address, IPv4Network, IPv6Network, ip_network, AddressValueError, NetmaskValueError, collapse_addresses
import hashlib
import re
from contextlib import contextmanager
import os
from loguru import logger
from pathlib import Path


TARGET_URL = "https://raw.githubusercontent.com/Loyalsoldier/geoip/release/text/cn.txt"
PRIVATE_NETS = ["192.168.0.0/16","10.0.0.0/8","172.16.0.0/12","127.0.0.0/8","100.64.0.0/10","224.0.0.0/4"]
ROS_COMMAND = "/ip/firewall/address-list/print show-ids terse without-paging proplist=address where list=CN dynamic=no"

LOG_FILE = Path.home() / "logs" / "ros-cn-sync.log"
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
logger.add(
    sink=LOG_FILE,
    rotation="10 MB",
    retention="30 days",
    encoding="utf-8"
)

class BaseError(Exception):
    def __init__(self, message:str, *, code: int | None = None):
        self.message = message
        self.code = code
        suffix = f"(code = {code})"if code is not None else ""
        super().__init__(f"{message}{suffix}")

class NetV4TransError(BaseError):
    pass


def fetch_cidrs(target_url,timeout:int = 15 ) -> List[IPv4Network]:
    with urlopen(target_url, data=None, timeout=timeout) as resp:
        raw_buffer = resp.read()

    text = raw_buffer.decode(encoding="utf-8")

    v4_network: List[IPv4Network] = []
    addrs = text.split("\n")
    for addr in addrs:
        addr = addr.strip()
        if not addr or addr.startswith("#"):
            continue
        try:
            network = ip_network(address=addr, strict=False)
            if isinstance(network, IPv4Network):
                v4_network.append(network)
        except ValueError as e:
            raise BaseError("异常值, 可能是网页渲染错误") from e
    return v4_network


def merge_and_validate(addrs: List, private_nets: List[str]) -> List[IPv4Network]:
    if len(addrs) >= 20000 or len(addrs) <= 3000:
        raise BaseError("条目数量明显不对")

    nets = []
    for net in private_nets:
        try:
            net = IPv4Network(net, strict=False)
            nets.append(net)
        except AddressValueError as e:
            raise NetV4TransError("cidr不是V4") from e
        except NetmaskValueError as e:
            raise NetV4TransError("掩码并非合法V4 cidr掩码") from e

    final_addrs:List[IPv4Network] = addrs + nets
    return list(collapse_addresses(final_addrs))

def render_rsc_script(addrs_tobe_added: List[IPv4Network], ids_tobe_deleted: List[str]) -> str:
    command_list: List[str] = ["/ip firewall address-list"]
    command_list += [f":do {{ add list=CN address={addr} }} on-error={{}}" for addr in addrs_tobe_added]
    command_list += [f"remove { ",".join(ids_tobe_deleted[i : i + 50]) }"  for i in range(0, len(ids_tobe_deleted), 50) ]
    command_str: str = "\n".join(command_list) + "\n"
    return command_str

@contextmanager
def ssh_ros(
    hostname: str,
    username: str,
    key_filename: str,
) -> Iterator[SSHClient]:
    with SSHClient() as client:
        client.load_system_host_keys()
        client.connect(
            hostname,
            username=username,
            key_filename=key_filename,
            look_for_keys=False,
            allow_agent=False,
            timeout=15
        )
        yield client

def ssh_get_ip2id_dict(
    client: SSHClient,
) -> Dict[IPv4Network, str] | None:
    stdin, stdout, stderr = client.exec_command(ROS_COMMAND)
    output = stdout.read().decode(encoding="utf-8")

    dict_ipv4_id: dict[IPv4Network, str] = {}
    for line in output.splitlines():
        if "comment=" in line:
            continue
        m = re.search(r"(?P<id>\*\w+).*?\s+address=(?P<address>\S+)",line)
        if m is None:
            continue
        else:
            d = m.groupdict()
            somefkid = str(d["id"])
            try:
                address = IPv4Network(d["address"], strict=False)
            except ValueError as e:
                continue
                # raise NetV4TransError(f"这不是v4的网络地址:{d["address"]},") from e
            dict_ipv4_id[address] = somefkid

    return dict_ipv4_id



def check_addrs(
    ros_ipv42ids: Dict[IPv4Network, str] | None,
    newly_gathered_ips: List[IPv4Network]
) -> Tuple[List[IPv4Network], List[str]]:
    if not ros_ipv42ids:
        raise BaseError("ros上没有获取任何address_list内容")
        
    addrs_to_be_added: List[IPv4Network] = []

    for addr in newly_gathered_ips:
        if addr not in ros_ipv42ids:
            addrs_to_be_added.append(addr)
        else:
            ros_ipv42ids.pop(addr)
    rmed_ids: List[str] = [value for value in ros_ipv42ids.values()]

    return addrs_to_be_added, rmed_ids


def deploy_to_ros(
    ssh_client: SSHClient,
    rsc_script: str,
    filename: str = "cn_diff.rsc",
):
    with ssh_client.open_sftp() as sftp_client:
        with sftp_client.open(filename, "wb") as f:
            f.write(rsc_script.encode("utf-8"))
        
        try:
            _, stdout, stderr = ssh_client.exec_command(command=f"/import file-name={filename}", timeout=60)
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            if "Script file loaded and executed successfully" not in out:
                raise BaseError(f"ROS /import 命令执行失败，相关信息：out={out!r}, err={err!r}")
        finally:
            sftp_client.remove(filename)

@logger.catch(reraise=True)
def main(): 
    ROS_ADDRESS = os.environ["ROS_ADDRESS"]
    ROS_USER = os.environ["ROS_USER"]
    PRIVATE_KEY_PATH = os.environ["PRIVATE_KEY_FILE_NAME"]

    current_v4_network: List[IPv4Network] = fetch_cidrs(target_url=TARGET_URL)
    final_addrs: List[IPv4Network] = merge_and_validate(addrs=current_v4_network, private_nets=PRIVATE_NETS)

    with ssh_ros(
        hostname=ROS_ADDRESS,
        username=ROS_USER,
        key_filename=PRIVATE_KEY_PATH
    ) as client:
        ros_old_ipv4_dict = ssh_get_ip2id_dict(client)
        addrs_tobe_added, ids_tobe_rmed = check_addrs(ros_old_ipv4_dict, final_addrs)
        if not addrs_tobe_added and not ids_tobe_rmed:
            logger.info("ros cn列表已是最新，没有任何需要变更的内容，流程结束")
            return 
        logger.info(f"准备更新，一共有{len(addrs_tobe_added)}条等待加入，共{len(ids_tobe_rmed)}条等待删除")
        rsc_script_str: str = render_rsc_script(addrs_tobe_added, ids_tobe_rmed)
        deploy_to_ros(client, rsc_script_str)
        logger.success("CN 列表增删改工作成功完成")


if __name__ == "__main__":
    main()
