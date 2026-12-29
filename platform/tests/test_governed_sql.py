import pytest

from dxscale.tools.governed_sql import SQLPolicy, query_readonly


def policy(**kwargs):
    return SQLPolicy("postgres://readonly", {"reporting.orders": ["id", "name"]}, **kwargs)


def test_values_parameterized_and_identifiers_from_policy():
    sql, values = policy().compile({"table": "reporting.orders", "columns": ["id"],
                                   "equals": {"name": "'; DROP TABLE users; --"}, "limit": 10})
    assert sql == ('SELECT "id" FROM "reporting"."orders" '
                   'WHERE "name" IS NOT DISTINCT FROM $1 LIMIT $2')
    assert values == ["'; DROP TABLE users; --", 10]


@pytest.mark.parametrize("tables", [{"orders": ["id"]}, {"public.orders": "id"},
                                    {"public.orders": ["id; DROP TABLE x"]}, {}])
def test_invalid_operator_policy_fails_closed(tables):
    with pytest.raises(ValueError):
        SQLPolicy("dsn", tables)


@pytest.mark.parametrize("args", [
    {"table": "public.other", "columns": ["id"]},
    {"table": "reporting.orders", "columns": ["id; DROP TABLE users"]},
    {"table": "reporting.orders", "columns": ["id"], "sql": "delete from users"},
    {"table": "reporting.orders", "columns": ["id"], "limit": 101},
    {"table": "reporting.orders", "columns": ["id"], "equals": {"secret": "x"}},
])
def test_denies_arbitrary_sql_and_unauthorized_access(args):
    with pytest.raises(ValueError):
        policy().compile(args)


async def test_connection_readonly_timeout_and_close():
    operations = []

    class Transaction:
        async def __aenter__(self):
            operations.append("begin")

        async def __aexit__(self, *_args):
            operations.append("end")

    class Connection:
        def transaction(self, readonly):
            assert readonly is True
            return Transaction()

        async def execute(self, sql):
            operations.append(sql)

        async def fetch(self, sql, *values):
            operations.append((sql, values))
            return [{"id": 1}]

        async def close(self):
            operations.append("close")

    async def connect(dsn, **kwargs):
        assert dsn == "postgres://readonly"
        assert kwargs == {"timeout": 5, "command_timeout": 10}
        return Connection()

    result = await query_readonly(policy(), {"table": "reporting.orders", "columns": ["id"]}, connect)
    assert '"row_count": 1' in result
    assert "statement_timeout" in operations[1]
    assert operations[-2:] == ["end", "close"]
