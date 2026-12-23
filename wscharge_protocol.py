"""
WsCharge Communication Protocol / API v6.0A (JSON)
Implements cabinet commands from 06-hardware-protocol/WsCharge Api.pdf:
  60 = Cabinet Login (Cabinet -> Server)
  90 = Cabinet Offline (Cabinet -> Server)
  64 = Query Cabinet Inventory (Server -> Cabinet -> Server)
  65 = Rent / Eject Power Bank (Server -> Cabinet -> Server)
  66 = Return Power Bank (Cabinet -> Server)
  80 = Force Eject Power Bank (Server -> Cabinet)
  81 = One-Click Full Bounce (Server -> Cabinet)
  67 = Remote Restart (Server -> Cabinet)
"""

import asyncio
import json
import time
from typing import Any, Callable, Dict, List, Optional


class CabinetState:
    def __init__(self, machine_id: str, simulated: bool = False):
        self.machine_id = machine_id
        self.simulated = simulated
        self.online = True
        self.last_seen = time.time()
        self.signal = "1F"
        self.iot_card = "SIMULATED-IOT" if simulated else ""
        # 8 slots matching the user's 8-slot hardware
        self.slots: Dict[str, Dict[str, Any]] = {
            f"{i:02d}": {
                "slot": f"{i:02d}",
                "battery_id": f"RV-ST01-B{i:02d}",
                "level": 100,
                "present": True,
            }
            for i in range(1, 9)
        }

    def available_slots(self, min_level: int = 80) -> List[Dict[str, Any]]:
        return [
            s for s in self.slots.values()
            if s["present"] and s["level"] >= min_level
        ]

    def pick_best_slot(self, min_level: int = 80) -> Optional[Dict[str, Any]]:
        avail = self.available_slots(min_level=min_level)
        if not avail:
            return None
        return max(avail, key=lambda s: s["level"])


class WsChargeManager:
    def __init__(self, on_return_callback: Optional[Callable[[str, str, str], None]] = None):
        self.cabinets: Dict[str, CabinetState] = {}
        self.writers: Dict[str, asyncio.StreamWriter] = {}
        self.on_return_callback = on_return_callback

    def register_simulated_station(self, machine_id: str = "RV-ST01") -> CabinetState:
        cab = CabinetState(machine_id=machine_id, simulated=True)
        self.cabinets[machine_id] = cab
        return cab

    async def handle_tcp_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        machine_id = None
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="ignore").strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                fn = msg.get("I")
                eid = msg.get("E")
                if eid:
                    machine_id = eid
                    self.writers[eid] = writer
                    if eid not in self.cabinets:
                        self.cabinets[eid] = CabinetState(eid, simulated=False)
                    self.cabinets[eid].last_seen = time.time()
                    self.cabinets[eid].online = True

                if fn == 60 and eid:
                    # Cabinet login -> immediately query inventory (64)
                    await self.send_command(eid, {"I": 64, "E": eid})
                elif fn == 90 and eid:
                    self.cabinets[eid].online = False
                elif fn == 64 and eid:
                    cab = self.cabinets[eid]
                    cab.iot_card = str(msg.get("K", cab.iot_card))
                    cab.signal = str(msg.get("X", cab.signal))
                    for item in msg.get("terminalArr", []):
                        slot = str(item.get("E", "")).zfill(2)
                        if slot in cab.slots:
                            cab.slots[slot]["battery_id"] = item.get("B", "")
                            cab.slots[slot]["level"] = int(item.get("D", 0))
                            cab.slots[slot]["present"] = bool(item.get("B"))
                elif fn == 66 and eid:
                    # Return power bank
                    slot = str(msg.get("L", "")).zfill(2)
                    bat_id = str(msg.get("B", ""))
                    if slot in self.cabinets[eid].slots:
                        self.cabinets[eid].slots[slot]["present"] = True
                        self.cabinets[eid].slots[slot]["battery_id"] = bat_id
                    if self.on_return_callback:
                        self.on_return_callback(eid, slot, bat_id)
        finally:
            if machine_id and machine_id in self.cabinets:
                self.cabinets[machine_id].online = False
            writer.close()

    async def send_command(self, machine_id: str, payload: Dict[str, Any]) -> bool:
        writer = self.writers.get(machine_id)
        if not writer:
            return False
        writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await writer.drain()
        return True

    async def eject_battery(self, machine_id: str, slot: str, force: bool = False) -> Dict[str, Any]:
        cab = self.cabinets.get(machine_id)
        if not cab or slot not in cab.slots:
            return {"ok": False, "error": "Station or slot not found"}
        if not cab.slots[slot]["present"]:
            return {"ok": False, "error": f"Slot {slot} is empty"}

        fn_code = 80 if force else 65
        cmd = {"I": fn_code, "E": machine_id, "L": slot}
        bat_id = cab.slots[slot]["battery_id"]

        if cab.simulated:
            cab.slots[slot]["present"] = False
            return {"ok": True, "simulated": True, "command": cmd, "slot": slot, "battery_id": bat_id}

        sent = await self.send_command(machine_id, cmd)
        if not sent:
            return {"ok": False, "error": "Station is offline"}
        cab.slots[slot]["present"] = False
        return {"ok": True, "simulated": False, "command": cmd, "slot": slot, "battery_id": bat_id}

    def simulate_return(self, machine_id: str, slot: str) -> Dict[str, Any]:
        cab = self.cabinets.get(machine_id)
        if not cab or slot not in cab.slots:
            return {"ok": False, "error": "Station or slot not found"}
        bat_id = cab.slots[slot]["battery_id"]
        cab.slots[slot]["present"] = True
        if self.on_return_callback:
            self.on_return_callback(machine_id, slot, bat_id)
        return {"ok": True, "slot": slot, "battery_id": bat_id}
