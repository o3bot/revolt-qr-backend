"""
WsCharge Communication Protocol v5.8P (Binary TCP)
Implements exact packet framing from 06-hardware-protocol/WsCharge Communication Protocol.pdf:
  Header: PacketLen(2B BE) | Command(1B) | VSN(1B=0x01) | CheckSum(1B) | Token(4B=11223344) | Payload
  0x60 = Cabinet Login & Response
  0x61 = Heartbeat & Response (every 30s)
  0x64 = Query Cabinet Inventory & Response
  0x65 = Borrow / Eject Power Bank & Response
  0x66 = Return Power Bank & Response
  0x80 = Force Eject Power Bank
  0x81 = Stacked One-Click Full Pop
  0x67 = Remote Restart Cabinet
"""

import asyncio
import struct
import time
from typing import Any, Callable, Dict, List, Optional

TOKEN = b"\x11\x22\x33\x44"
LEVEL_MAP = {0: 20, 1: 40, 2: 60, 3: 80, 4: 100}


def build_packet(cmd: int, payload: bytes = b"", checksum_zero: bool = True) -> bytes:
    """Build a WsCharge v5.8P binary TCP packet."""
    if checksum_zero or len(payload) <= 1:
        csum = 0
    else:
        csum = 0
        for b in payload:
            csum ^= b
    packet_len = 7 + len(payload)  # cmd(1) + vsn(1) + csum(1) + token(4) + payload
    return struct.pack(">HBBB4s", packet_len, cmd, 0x01, csum, TOKEN) + payload


def decode_terminal_id(raw8: bytes) -> str:
    """Decode 8-byte Terminal ID (4 ASCII prefix bytes + 4 BCD/hex bytes)."""
    prefix = raw8[:4].decode("ascii", errors="ignore").strip("\x00")
    suffix = raw8[4:].hex().upper()
    return f"{prefix}{suffix}"


class CabinetState:
    def __init__(self, machine_id: str, simulated: bool = False):
        self.machine_id = machine_id
        self.simulated = simulated
        self.online = True
        self.last_seen = time.time()
        self.slots: Dict[str, Dict[str, Any]] = {
            f"{i:02d}": {
                "slot": f"{i:02d}",
                "battery_id": f"{machine_id}-B{i:02d}" if simulated else "",
                "level": 100 if simulated else 0,
                "present": simulated,
            }
            for i in range(1, 9)
        }

    def available_slots(self, min_level: int = 60) -> List[Dict[str, Any]]:
        return [
            s for s in self.slots.values()
            if s["present"] and s["level"] >= min_level
        ]

    def pick_best_slot(self, min_level: int = 60) -> Optional[Dict[str, Any]]:
        avail = self.available_slots(min_level=min_level)
        if not avail:
            # Fallback to any present battery if all are charging
            any_present = [s for s in self.slots.values() if s["present"]]
            return max(any_present, key=lambda s: s["level"]) if any_present else None
        return max(avail, key=lambda s: s["level"])


class WsChargeManager:
    def __init__(
        self,
        on_return_callback: Optional[Callable[[str, str, str], None]] = None,
        allowed_machines: Optional[set[str]] = None,
    ):
        self.cabinets: Dict[str, CabinetState] = {}
        self.writers: Dict[str, asyncio.StreamWriter] = {}
        self.on_return_callback = on_return_callback
        self.allowed_machines = allowed_machines or set()

    def register_simulated_station(self, machine_id: str = "RV-ST01") -> CabinetState:
        cab = CabinetState(machine_id=machine_id, simulated=True)
        self.cabinets[machine_id] = cab
        return cab

    async def handle_tcp_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        machine_id: Optional[str] = None
        print(f"[WSCHARGE] TCP connected from {peer}", flush=True)
        try:
            while True:
                len_bytes = await reader.readexactly(2)
                pkt_len = struct.unpack(">H", len_bytes)[0]
                if pkt_len < 7 or pkt_len > 4096:
                    print(f"[WSCHARGE] Invalid pkt_len={pkt_len} from {peer}", flush=True)
                    break
                body = await reader.readexactly(pkt_len)
                cmd = body[0]
                payload = body[7:]

                if cmd == 0x60:
                    # Login: Rand(4) + Magic(2) + SnLen(2) + ProductSn
                    if len(payload) >= 8:
                        sn_len = struct.unpack(">H", payload[6:8])[0]
                        sn_raw = payload[8:8 + sn_len]
                        machine_id = sn_raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                    if not machine_id:
                        machine_id = f"UNKNOWN-{peer[0]}"
                    if self.allowed_machines and machine_id not in self.allowed_machines:
                        print(f"[WSCHARGE] Rejected unauthorized machine {machine_id} from {peer}", flush=True)
                        writer.write(build_packet(0x60, b"\x00"))
                        await writer.drain()
                        break
                    print(f"[WSCHARGE] Login 0x60 from {machine_id}", flush=True)
                    self.writers[machine_id] = writer
                    if machine_id not in self.cabinets:
                        self.cabinets[machine_id] = CabinetState(machine_id, simulated=False)
                    self.cabinets[machine_id].online = True
                    self.cabinets[machine_id].last_seen = time.time()

                    # Reply Login Success (0x01) + immediately Query Inventory (0x64)
                    writer.write(build_packet(0x60, b"\x01"))
                    writer.write(build_packet(0x64, b""))
                    await writer.drain()

                elif cmd == 0x61:
                    # Heartbeat -> echo back
                    if machine_id and machine_id in self.cabinets:
                        self.cabinets[machine_id].last_seen = time.time()
                        self.cabinets[machine_id].online = True
                    writer.write(build_packet(0x61, b""))
                    await writer.drain()

                elif cmd == 0x64 and machine_id:
                    # Inventory response: RemainNum(1) + N * [Slot(1) + TermID(8) + Level(1)]
                    cab = self.cabinets[machine_id]
                    cab.last_seen = time.time()
                    # Reset all slots to empty before populating reported batteries
                    for s in cab.slots.values():
                        s["present"] = False
                        s["level"] = 0
                    if len(payload) >= 1:
                        remain = payload[0]
                        offset = 1
                        for _ in range(remain):
                            if offset + 10 > len(payload):
                                break
                            slot_num = payload[offset]
                            term_id = decode_terminal_id(payload[offset + 1:offset + 9])
                            lvl_code = payload[offset + 9]
                            slot_key = f"{slot_num:02d}"
                            if slot_key in cab.slots:
                                cab.slots[slot_key]["present"] = True
                                cab.slots[slot_key]["battery_id"] = term_id
                                cab.slots[slot_key]["level"] = LEVEL_MAP.get(lvl_code, 80)
                            offset += 10
                    print(f"[WSCHARGE] Inventory 0x64 for {machine_id}: {len(cab.available_slots(0))} batteries", flush=True)

                elif cmd == 0x65 and machine_id:
                    # Borrow/Eject response: Slot(1) + Result(1) + TermID(8)
                    print(f"[WSCHARGE] Eject response 0x65 for {machine_id}: {payload.hex()}", flush=True)
                    writer.write(build_packet(0x64, b""))
                    await writer.drain()

                elif cmd == 0x66 and machine_id:
                    # Return power bank: Slot(1) + TermID(8)
                    if len(payload) >= 9:
                        slot_num = payload[0]
                        term_id = decode_terminal_id(payload[1:9])
                        slot_key = f"{slot_num:02d}"
                        print(f"[WSCHARGE] Return 0x66 for {machine_id} slot {slot_key} bat {term_id}", flush=True)
                        if slot_key in self.cabinets[machine_id].slots:
                            self.cabinets[machine_id].slots[slot_key]["present"] = True
                            self.cabinets[machine_id].slots[slot_key]["battery_id"] = term_id
                        # Acknowledge return (0x01) + refresh inventory
                        writer.write(build_packet(0x66, b"\x01"))
                        writer.write(build_packet(0x64, b""))
                        await writer.drain()
                        if self.on_return_callback:
                            self.on_return_callback(machine_id, slot_key, term_id)

                else:
                    print(f"[WSCHARGE] Cmd 0x{cmd:02x} from {machine_id or peer}: {payload.hex()}", flush=True)

        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            print(f"[WSCHARGE] Error from {machine_id or peer}: {exc}", flush=True)
        finally:
            if machine_id and machine_id in self.cabinets:
                self.cabinets[machine_id].online = False
            try:
                writer.close()
            except Exception:
                pass

    async def send_binary(self, machine_id: str, cmd: int, payload: bytes = b"") -> bool:
        writer = self.writers.get(machine_id)
        if not writer:
            return False
        writer.write(build_packet(cmd, payload))
        await writer.drain()
        return True

    async def send_command(self, machine_id: str, payload: Dict[str, Any]) -> bool:
        """Bridge legacy dict admin commands (81=pop all, 67=restart) to binary packets."""
        fn = payload.get("I")
        if fn == 81:
            return await self.send_binary(machine_id, 0x81, b"")
        if fn == 67:
            return await self.send_binary(machine_id, 0x67, b"")
        return False

    async def eject_battery(self, machine_id: str, slot: str, force: bool = False) -> Dict[str, Any]:
        cab = self.cabinets.get(machine_id)
        if not cab or slot not in cab.slots:
            return {"ok": False, "error": "Station or slot not found"}
        if not cab.slots[slot]["present"]:
            return {"ok": False, "error": f"Slot {slot} is empty"}

        slot_int = int(slot)
        cmd_byte = 0x80 if force else 0x65
        bat_id = cab.slots[slot]["battery_id"]

        if cab.simulated:
            cab.slots[slot]["present"] = False
            return {"ok": True, "simulated": True, "command": {"cmd": hex(cmd_byte), "slot": slot}, "slot": slot, "battery_id": bat_id}

        sent = await self.send_binary(machine_id, cmd_byte, bytes([slot_int]))
        if not sent:
            return {"ok": False, "error": "Station is offline"}
        cab.slots[slot]["present"] = False
        return {"ok": True, "simulated": False, "command": {"cmd": hex(cmd_byte), "slot": slot}, "slot": slot, "battery_id": bat_id}

    def simulate_return(self, machine_id: str, slot: str) -> Dict[str, Any]:
        cab = self.cabinets.get(machine_id)
        if not cab or slot not in cab.slots:
            return {"ok": False, "error": "Station or slot not found"}
        bat_id = cab.slots[slot]["battery_id"]
        cab.slots[slot]["present"] = True
        if self.on_return_callback:
            self.on_return_callback(machine_id, slot, bat_id)
        return {"ok": True, "slot": slot, "battery_id": bat_id}
