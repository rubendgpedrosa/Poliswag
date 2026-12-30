"""The read-only guard and the error handling of Hermiswag's map MCP server."""

import io
import json
from unittest.mock import MagicMock

import pymysql
import pytest

from scripts import hermiswag_mapdb_server as mapdb


@pytest.fixture
def database(mocker):
    connect = mocker.patch.object(mapdb, "_connect", return_value=MagicMock())
    db = connect.return_value.__enter__.return_value
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.description = [("name",)]
    cursor.fetchmany.return_value = [("x",)]
    return db, cursor


def executed(cursor):
    return cursor.execute.call_args.args[0]


def call(name, arguments):
    return mapdb.handle(
        {"method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )


@pytest.mark.parametrize(
    "sql",
    [
        "",
        None,
        "DELETE FROM gym",
        "/* SELECT */ DELETE FROM gym",
        "-- SELECT\nDROP TABLE gym",
        "SELECT 1; DROP TABLE gym",
        "SELECT ';' ; DROP TABLE gym",
        "SELECT 'a\\'b'; DROP TABLE gym",
        "SELECT 1 # '\n; DROP TABLE gym",
        "'x' SELECT 1",
        "SET STATEMENT max_statement_time=0 FOR SELECT 1",
    ],
)
def test_refuses_anything_but_one_read_statement(database, sql):
    with pytest.raises(ValueError):
        mapdb.run_query(sql)
    database[1].execute.assert_not_called()


@pytest.mark.parametrize(
    "literal", ["'Mural #2'", "'a;b'", "'x -- y'", "'/* z */'", '"it\'s #1"']
)
def test_text_inside_quotes_reaches_the_database_unchanged(database, literal):
    sql = f"SELECT name FROM gym WHERE name = {literal} LIMIT 5"
    mapdb.run_query(sql + ";")
    assert executed(database[1]).endswith(f"FOR {sql}")


def test_comments_are_removed_including_executable_ones(database):
    mapdb.run_query("SELECT 1--1 /*! , SLEEP(99) */ FROM gym -- note ; here\n# end")
    assert executed(database[1]).split(" FOR ", 1)[1].split() == [
        "SELECT",
        "1--1",
        "FROM",
        "gym",
    ]


def test_select_is_limited_in_time_rows_and_memory(database):
    db, cursor = database
    cursor.fetchmany.return_value = [("x",)] * (mapdb.MAX_ROWS + 1)
    result = mapdb.run_query("SELECT name FROM spawn_history")
    assert executed(cursor).startswith(
        "SET STATEMENT max_statement_time=10, sql_select_limit=501 FOR "
    )
    db.cursor.assert_called_once_with(pymysql.cursors.SSCursor)
    cursor.fetchmany.assert_called_once_with(mapdb.MAX_ROWS + 1)
    cursor.fetchall.assert_not_called()
    assert result["truncated"] and result["row_count"] == mapdb.MAX_ROWS


def test_show_runs_as_written(database):
    mapdb.run_query("SHOW TABLES")
    assert executed(database[1]) == "SHOW TABLES"


def test_non_text_topic_is_accepted(mocker, tmp_path):
    (tmp_path / "a.md").write_text("## Gyms\ntext\n")
    mocker.patch.object(mapdb, "KNOWLEDGE", tmp_path)
    assert call("community_knowledge", {"topic": 5})["isError"] is False


@pytest.mark.parametrize("error", [OSError("/secret/path"), KeyError("MAPDB_HOST")])
def test_configuration_failure_is_an_error_reply(mocker, error):
    mocker.patch.object(mapdb, "_env", side_effect=error)
    reply = call("map_query", {"sql": "SELECT 1"})
    assert reply["isError"] is True
    assert reply["content"][0]["text"] == f"Erro: {type(error).__name__}"


def test_bad_arguments_do_not_stop_the_server(mocker):
    requests = [
        {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "map_query", "arguments": [1]},
        },
        {"id": 2, "method": "ping"},
    ]
    mocker.patch.object(
        mapdb.sys, "stdin", io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
    )
    output = mocker.patch.object(mapdb.sys, "stdout", io.StringIO())
    mapdb.main()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert replies[0]["result"]["isError"] is True
    assert replies[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
