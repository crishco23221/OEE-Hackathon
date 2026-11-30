"""Имитатор контроллера ТПА с сервером OPC UA - чтобы проверить шлюз без настоящего станка.

    python -m gateway.tpa_simulator                 # opc.tcp://127.0.0.1:4840/tpa/, цикл 30 с ускорен ×10
    python -m gateway.opcua_gateway --config gateway/config.example.json   # во втором окне

Теги (ns=2): TPA01.State (Boolean, True - работает), TPA01.CycleCounter (UInt32),
TPA01.LastCycleTime (Double, с), TPA01.ActiveCavities (Int32), TPA01.AlarmText (String).
Раз в несколько минут станок «ломается»: State=False и текст аварии, через минуту-две снова работает.
"""
from __future__ import annotations

import argparse
import asyncio
import random

from asyncua import Server, ua

NAMESPACE = "urn:kdr:tpa-simulator"
ALARMS = ["Зафиксировано падение давления в контуре", "Нижний уровень в бункере",
          "Перегрев зоны 3 материального цилиндра", "Ошибка датчика положения формы"]


async def build_server(endpoint: str = "opc.tcp://127.0.0.1:4840/tpa/") -> tuple[Server, dict]:
    server = Server()
    await server.init()
    server.set_endpoint(endpoint)
    server.set_server_name("TPA-01 simulator")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
    ns = await server.register_namespace(NAMESPACE)
    obj = await server.nodes.objects.add_object(ua.NodeId("TPA01", ns), "TPA01")

    async def var(name: str, value, vtype):
        return await obj.add_variable(ua.NodeId(f"TPA01.{name}", ns), name, ua.Variant(value, vtype))

    tags = {
        "state": await var("State", True, ua.VariantType.Boolean),
        "cycle_counter": await var("CycleCounter", 0, ua.VariantType.UInt32),
        "cycle_time": await var("LastCycleTime", 30.0, ua.VariantType.Double),
        "cavities": await var("ActiveCavities", 2, ua.VariantType.Int32),
        "alarm": await var("AlarmText", "", ua.VariantType.String),
    }
    return server, tags


async def write(tags: dict, name: str, value) -> None:
    node = tags[name]
    vtype = await node.read_data_type_as_variant_type()
    await node.write_value(ua.DataValue(ua.Variant(value, vtype)))


async def simulate(tags: dict, cycle_s: float, speed: float) -> None:
    counter = 0
    while True:
        # работа: от 3 до 10 минут (в масштабе)
        for _ in range(random.randint(6, 20)):
            dur = cycle_s * random.uniform(0.97, 1.15)
            await asyncio.sleep(dur / speed)
            counter += 1
            await write(tags, "cycle_time", round(dur, 1))
            await write(tags, "cycle_counter", counter)
        # остановка с аварией
        await write(tags, "state", False)
        await write(tags, "alarm", random.choice(ALARMS))
        await asyncio.sleep(random.uniform(60, 150) / speed)
        await write(tags, "alarm", "")
        await write(tags, "state", True)


async def main_async(endpoint: str, cycle_s: float, speed: float) -> None:
    server, tags = await build_server(endpoint)
    async with server:
        print(f"Имитатор ТПА: {endpoint} (namespace {NAMESPACE}), цикл {cycle_s} с, ускорение ×{speed:g}")
        await simulate(tags, cycle_s, speed)


def main() -> None:
    p = argparse.ArgumentParser(description="Имитатор контроллера ТПА (OPC UA)")
    p.add_argument("--endpoint", default="opc.tcp://127.0.0.1:4840/tpa/")
    p.add_argument("--cycle", type=float, default=30)
    p.add_argument("--speed", type=float, default=10)
    a = p.parse_args()
    try:
        asyncio.run(main_async(a.endpoint, a.cycle, a.speed))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
