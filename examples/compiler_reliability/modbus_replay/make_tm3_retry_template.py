"""Compose expansion hardware and local Modbus channels for a replay."""

import argparse
from pathlib import Path
from xml.etree import ElementTree as ET


FIXTURES = Path(__file__).resolve().parents[3] / "tests/fixtures"
SERIAL_ADDRESSING = "HardwareConfiguration/Plc/SerialLineConfiguration/Addressing"
ETHERNET_DEVICES = "HardwareConfiguration/Plc/Cpu/EthernetConfiguration/ModbusTcpSlave/Devices"


def write_template(destination, *, ethernet=False):
    expansion = ET.parse(FIXTURES / "official_tm200ce40t_tm3dq16t.smbp")
    master = ET.parse(FIXTURES / "official_tm200ce40t_modbus_bare_abort_read.smbp")
    expansion.find(SERIAL_ADDRESSING).text = master.findtext(SERIAL_ADDRESSING)
    if ethernet:
        remote = ET.SubElement(expansion.find(ETHERNET_DEVICES), "RemoteServer")
        for tag, value in {
            "DeviceId": "0",
            "Address": "",
            "DeviceGeneralType": "IoScannerOther",
            "DeviceTypeName": "Generic Device",
            "DeviceTypeId": "23",
            "SlaveAddress": "127.0.0.1",
            "ResetVariable": "",
            "Name": "Local replay peer",
            "InitRequestUnitId": "1",
            "ChannelUnitId": "1",
            "Timeout": "10",
        }.items():
            ET.SubElement(remote, tag).text = value
    expansion.write(destination, encoding="utf-8", xml_declaration=True)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--ethernet", action="store_true",
                        help="configure a loopback remote at Ethernet Id 1")
    args = parser.parse_args()
    write_template(args.destination, ethernet=args.ethernet)
