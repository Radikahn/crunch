import asyncio

from crunch_gateway.llm import FairQueue


async def _run(q, user, order, hold):
    async with q.slot(user):
        order.append(user)
        await hold.wait()


def test_round_robin_across_users():
    async def main():
        q = FairQueue(capacity=1, per_user=1)
        order: list[str] = []

        async def work(user):
            async with q.slot(user):
                order.append(user)
                await asyncio.sleep(0.005)

        tasks = [asyncio.create_task(work(u)) for u in ["a", "a", "a", "b", "c"]]
        await asyncio.gather(*tasks)
        return order
    # a grabs the slot first, then b and c get a turn before a's backlog.
    assert asyncio.run(main()) == ["a", "b", "c", "a", "a"]


def test_capacity_and_per_user_cap():
    async def main():
        q = FairQueue(capacity=3, per_user=2)
        order: list[str] = []
        hold = asyncio.Event()
        tasks = [asyncio.create_task(_run(q, u, order, hold)) for u in ["a", "a", "a", "b"]]
        await asyncio.sleep(0.01)
        snapshot = (sorted(order), q.in_flight, q.queued())
        hold.set()
        await asyncio.gather(*tasks)
        return snapshot
    assert asyncio.run(main()) == (["a", "a", "b"], 3, 1)


def test_cancelled_waiter_frees_turn():
    async def main():
        q = FairQueue(capacity=1, per_user=1)
        order: list[str] = []
        hold = asyncio.Event()
        t1 = asyncio.create_task(_run(q, "a", order, hold))
        await asyncio.sleep(0)
        t2 = asyncio.create_task(_run(q, "b", order, hold))
        t3 = asyncio.create_task(_run(q, "c", order, hold))
        await asyncio.sleep(0.01)
        t2.cancel()
        hold.set()
        await asyncio.gather(t1, t3)
        return order, q.in_flight, q.queued()
    assert asyncio.run(main()) == (["a", "c"], 0, 0)
