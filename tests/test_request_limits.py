from gfjproxy import request_limits


def test_redis_rate_limit_uses_server_time_and_atomic_increment(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.args = None

        def eval(self, *args):
            self.args = args
            return [3, 17]

    client = FakeRedis()
    monkeypatch.setattr(request_limits, "get_redis_client", lambda: client)

    allowed, retry_after = request_limits.allow_request("test", "192.0.2.4", 3, 60)

    assert allowed is True
    assert retry_after == 17
    script = client.args[0]
    assert "redis.call('TIME')" in script
    assert "redis.call('INCR', key)" in script
    assert client.args[3] == 60


def test_rate_limit_rejects_after_limit(monkeypatch):
    class FakeRedis:
        def eval(self, *_args):
            return [4, 12]

    monkeypatch.setattr(request_limits, "get_redis_client", lambda: FakeRedis())
    assert request_limits.allow_request("test", "192.0.2.4", 3, 60) == (False, 12)
