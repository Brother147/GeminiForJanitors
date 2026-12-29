from gfjproxy import stream_capacity


def test_local_capacity_is_exclusive_and_release_is_idempotent(monkeypatch):
    monkeypatch.setattr(stream_capacity, "get_redis_client", lambda: None)
    stream_capacity._LOCAL_SEMAPHORES.clear()

    release = stream_capacity.acquire_capacity_slot("test", 1, 60)
    assert release is not None
    assert stream_capacity.acquire_capacity_slot("test", 1, 60) is None

    release()
    release()
    second = stream_capacity.acquire_capacity_slot("test", 1, 60)
    assert second is not None
    second()


def test_redis_capacity_uses_server_time_for_distributed_leases(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.args = None

        def eval(self, *args):
            self.args = args
            return 1

        def zrem(self, *_args):
            return 1

    client = FakeRedis()
    monkeypatch.setattr(stream_capacity, "get_redis_client", lambda: client)

    release = stream_capacity.acquire_capacity_slot("test", 4, 300)
    assert release is not None
    script = client.args[0]
    assert "redis.call('TIME')" in script
    assert client.args[3:5] == (300, 4)
    release()
