"""wechat-reader tests for quoted, mentions_me and mentions_all (#68)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
import zstandard
from conftest import settings_args
from wechat_fakes import FakeWeChatStore, create_msg_table, insert_message
from wechat_cli.core.messages import _XML_PARSE_MAX_LEN

from readers import wechat

GROUP, GROUP_TABLE = "1001@chatroom", "Msg_11111111111111111111111111111111"
DM, DM_TABLE = "wxid_alice", "Msg_22222222222222222222222222222222"
QUOTE_TYPE = (57 << 32) | 49
TS = 1794285100
ORIGINAL_ID = 7000000000000000001
NAMES = {GROUP: "Logistics Group", "wxid_alice": "Alice Example", "wxid_bob": "Bob Example", "wxid_self": "Me Example"}
# Name2Id differs per database: rowid 1 is a different person in each, and rowid 9 is in neither
NAME2ID = ({1: "wxid_alice", 2: "wxid_bob", 3: "wxid_self", 4: GROUP}, {1: "wxid_self", 2: "wxid_alice"})
GROUP_SENDER, UNKNOWN_SENDER = 4, 9

# Placeholders of ordinary messages (the upstream's labels)
IMAGE, VIDEO, STICKER = "[\u56fe\u7247]", "[\u89c6\u9891]", "[\u8868\u60c5]"
FILE, LINK, APP = "[\u6587\u4ef6]", "[\u94fe\u63a5]", "[\u94fe\u63a5/\u6587\u4ef6]"
REPLY = "\u56de\u590d"
QUOTED_MESSAGE = "[\u5f15\u7528\u6d88\u606f]"


def quote_xml(content="Shall we ship today?", *, title="OK, go ahead", ref_type=1, svrid=ORIGINAL_ID,
              chatusr="wxid_alice", fromusr=GROUP, displayname="Alice Example", createtime=TS - 5):
    return (
        f"<msg><appmsg><title>{escape(title)}</title><type>57</type><refermsg>"
        f"<type>{ref_type}</type><svrid>{svrid}</svrid><fromusr>{fromusr}</fromusr><chatusr>{chatusr}</chatusr>"
        f"<displayname>{displayname}</displayname><content>{escape(content)}</content>"
        f"<createtime>{createtime}</createtime></refermsg></appmsg></msg>"
    )


def msgsource(users):
    return f"<msgsource><atuserlist><![CDATA[{users}]]></atuserlist><silence>0</silence></msgsource>"


class Env:
    """Two fictional message databases, each with a table for the same group and the same 1:1 chat."""

    def __init__(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.tmp_path, self.capsys = tmp_path, capsys
        self.keys = ["message/message_0.db", "message/message_1.db"]
        self.paths = [tmp_path / key for key in self.keys]
        self.paths[0].parent.mkdir()
        contexts = []
        for path, name2id in zip(self.paths, NAME2ID, strict=True):
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
                conn.executemany("INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)", name2id.items())
                for username, table in ((GROUP, GROUP_TABLE), (DM, DM_TABLE)):
                    create_msg_table(conn, table)
                    contexts.append({"db_path": str(path), "table_name": table, "username": username,
                                     "display_name": NAMES[username], "is_group": username == GROUP})
                conn.commit()
        self.contexts = contexts
        self.key_to_path: dict[str, str | None] = {k: str(p) for k, p in zip(self.keys, self.paths, strict=True)}
        self.self_id = "wxid_self"

    def add(self, table, local_id, local_type, content, *, db=0, sender=2, ts=TS + 100, **kwargs):
        with closing(sqlite3.connect(self.paths[db])) as conn:
            insert_message(conn, table, local_id, local_type, ts, sender, content, **kwargs)
            conn.commit()

    def run(self, *args):
        store = FakeWeChatStore(db_dir=self.tmp_path, names=NAMES, contexts=self.contexts, self_id=self.self_id,
                                msg_db_keys=self.keys, key_to_path=self.key_to_path)
        code = wechat.main([*settings_args(self.tmp_path), *args], store_factory=store.factory)
        out = json.loads(self.capsys.readouterr().out)
        assert code == 0, out
        return out

    def message(self, local_id, conversation=GROUP):
        """The one message with this id, and the failures of the run that returned it."""
        out = self.run("messages", conversation)
        [message] = [m for m in out["messages"] if m["id"] == local_id]
        return message, out["failures"]


@pytest.fixture
def env(tmp_path, capsys):
    return Env(tmp_path, capsys)


def iso(ts):
    return wechat._iso(ts)


@pytest.mark.parametrize("args", [("messages", GROUP), ("search", "ahead"), ("recent", "--since", "2026-01-01")])
def test_every_command_reports_quote_and_mentions(env, args):
    env.add(GROUP_TABLE, 1, 1, "wxid_self:\nShall we go ahead today?", sender=3, ts=TS, server_id=ORIGINAL_ID)
    env.add(GROUP_TABLE, 2, QUOTE_TYPE, "wxid_bob:\n" + quote_xml("Shall we go ahead today?", chatusr="wxid_self"),
            source=msgsource("wxid_self"))

    out = env.run(*args)

    assert out["failures"] == []
    original, reply = out["messages"]
    assert (original["quoted"], original["mentions_me"], original["mentions_all"]) == (None, False, False)
    assert reply["quoted"] == {"author": "Me Example", "time": iso(TS), "text": "Shall we go ahead today?", "is_self": True}
    assert (reply["mentions_me"], reply["mentions_all"]) == (True, False)


def test_quoted_text_is_full_while_text_keeps_its_cut_line(env):
    long_text = "word " * 60 + "\nlast  line"
    assert len(long_text) > 160
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, zstandard.ZstdCompressor().compress(("wxid_bob:\n" + quote_xml(long_text)).encode()), ct=4)

    message, failures = env.message(1)

    assert failures == []
    assert message["quoted"]["text"] == long_text
    assert message["text"] == f"OK, go ahead\n  \u21b3 {REPLY} Alice Example: " + ("word " * 60)[:160] + "..."


def test_quote_longer_than_the_upstream_parser_limit_is_reported_in_full(env):
    long_text = "a long line\n" * 2000
    xml = quote_xml(long_text)
    assert len(xml) > _XML_PARSE_MAX_LEN
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, "wxid_bob:\n" + xml)

    message, failures = env.message(1)

    assert failures == []
    assert message["quoted"] == {"author": "Alice Example", "time": iso(TS - 5), "text": long_text, "is_self": False}
    assert message["text"] == APP  # what the upstream prints when it does not parse the document
    assert message["raw"] == xml


@pytest.mark.parametrize(("db", "sender"), [(0, 3), (1, 1)])
def test_author_comes_from_the_original_in_any_database(env, db, sender):
    """The quote data names someone else, so the author can only come from the original."""
    env.add(DM_TABLE, 1, 1, "Original", db=db, sender=sender, ts=TS, server_id=ORIGINAL_ID)
    env.add(DM_TABLE, 2, QUOTE_TYPE, quote_xml("Original", chatusr="wxid_alice", fromusr="wxid_alice"), sender=1)

    message, failures = env.message(2, DM)

    assert failures == []
    assert message["quoted"] == {"author": "Me Example", "time": iso(TS), "text": "Original", "is_self": True}


def test_original_in_another_conversation_is_not_used(env):
    env.add(GROUP_TABLE, 1, 1, "wxid_self:\nElsewhere", sender=3, server_id=ORIGINAL_ID)
    env.add(DM_TABLE, 2, QUOTE_TYPE, quote_xml(), sender=1)
    assert env.message(2, DM)[0]["quoted"]["author"] is None


def test_missing_original_falls_back_to_quote_data_only_in_groups(env):
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(chatusr="wxid_self"))
    env.add(GROUP_TABLE, 2, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(chatusr="", fromusr="wxid_alice"))
    env.add(GROUP_TABLE, 3, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(chatusr="", fromusr=GROUP))
    env.add(DM_TABLE, 4, QUOTE_TYPE, quote_xml(chatusr="wxid_self", fromusr="wxid_alice"), sender=1)

    out = env.run("recent", "--since", "2026-01-01")

    assert out["failures"] == []
    quoted = {m["id"]: m["quoted"] for m in out["messages"]}
    common = {"time": iso(TS - 5), "text": "Shall we ship today?"}
    assert quoted[1] == {"author": "Me Example", "is_self": True, **common}
    assert quoted[2] == {"author": "Alice Example", "is_self": False, **common}
    assert quoted[3] == {"author": None, "is_self": None, **common}
    assert quoted[4] == {"author": None, "is_self": None, **common}


def test_original_without_a_known_sender(env):
    """The row is found, but its sender is not in Name2Id or is the group itself: only a group uses the quote data."""
    env.add(GROUP_TABLE, 1, 10000, "<sysmsg/>", sender=GROUP_SENDER, ts=TS, server_id=501)
    env.add(GROUP_TABLE, 2, 10000, "<sysmsg/>", sender=UNKNOWN_SENDER, ts=TS, server_id=502)
    env.add(DM_TABLE, 3, 1, "Original", sender=UNKNOWN_SENDER, ts=TS, server_id=503)
    env.add(GROUP_TABLE, 4, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(svrid=501, chatusr="wxid_self"))
    env.add(GROUP_TABLE, 5, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(svrid=502, chatusr="wxid_alice"))
    env.add(DM_TABLE, 6, QUOTE_TYPE, quote_xml(svrid=503), sender=1)

    quoted = {m["id"]: m["quoted"] for m in env.run("recent", "--since", "2026-01-01")["messages"]}

    assert {q["time"] for i, q in quoted.items() if i >= 4} == {iso(TS)}, "every original was found"
    assert (quoted[4]["author"], quoted[4]["is_self"]) == ("Me Example", True)
    assert (quoted[5]["author"], quoted[5]["is_self"]) == ("Alice Example", False)
    assert (quoted[6]["author"], quoted[6]["is_self"]) == (None, None)


def test_unreadable_database_is_reported_when_an_original_is_not_found(env):
    env.contexts = [c for c in env.contexts if c["db_path"] == str(env.paths[0])]
    env.key_to_path[env.keys[1]] = None
    env.add(DM_TABLE, 1, QUOTE_TYPE, quote_xml(), sender=1)

    message, failures = env.message(1, DM)

    assert message["quoted"]["author"] is None
    assert len(failures) == 1 and env.keys[1] in failures[0]


def test_corrupt_database_is_reported_when_an_original_is_not_found(env):
    env.contexts = [c for c in env.contexts if c["db_path"] == str(env.paths[0])]
    env.paths[1].write_bytes(b"not a database" * 100)
    env.add(DM_TABLE, 1, QUOTE_TYPE, quote_xml(), sender=1)

    message, failures = env.message(1, DM)

    assert message["quoted"]["author"] is None
    assert len(failures) == 1 and "message_1.db" in failures[0]


def test_many_quotes_are_looked_up_in_batches(env, monkeypatch):
    """The number of queries must not grow with the number of quotes."""
    count = 600
    with closing(sqlite3.connect(env.paths[0])) as home, closing(sqlite3.connect(env.paths[1])) as other:
        for i in range(count):
            insert_message(other, DM_TABLE, i + 1, 1, TS, 1, f"Original {i}", server_id=5000 + i)
            insert_message(home, DM_TABLE, i + 1, QUOTE_TYPE, TS + 100, 1, quote_xml(f"Original {i}", svrid=5000 + i))
        home.commit()
        other.commit()
    statements = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    out = env.run("recent", "--since", "2026-01-01", "--limit", str(count))

    assert len(out["messages"]) == count
    assert all(m["quoted"]["is_self"] is True for m in out["messages"])
    assert 0 < len(statements) < 40


@pytest.mark.parametrize(("ref_type", "content", "expected"), [
    (3, 'wxid_alice:\n<msg><img md5="00"/></msg>', IMAGE),
    (3, "", IMAGE),
    (43, "clip", VIDEO),
    (47, "<msg><emoji broken", STICKER),
    (49, "<msg><appmsg><title>plan.pdf</title><type>6</type></appmsg></msg>", f"{FILE} plan.pdf"),
    (49, "wxid_alice:\n<msg><appmsg><title>News</title><type>5</type></appmsg></msg>", f"{LINK} News"),
    (49, "<msg><appmsg><title>Notes</title><type>19</type></appmsg></msg>", f"{APP} Notes"),
    (49, "<msg><appmsg><title>News</title><type>5</type></appmsg>" + "<x/>" * 6000 + "</msg>", f"{LINK} News"),
    (49, quote_xml("Older words", title="First line\n" + "second line " * 40), "First line\n" + "second line " * 40),
    (49, "Agenda:\nwords stored without XML", "Agenda:\nwords stored without XML"),
    (49, "", APP),
    (0, "", QUOTED_MESSAGE),
    ("", "Words without a type", "Words without a type"),
])
def test_quoted_non_text_shows_a_placeholder(env, ref_type, content, expected):
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(content, ref_type=ref_type))
    message, failures = env.message(1)
    assert failures == []
    assert message["quoted"]["text"] == expected


@pytest.mark.parametrize("content", ["wxid_bob:\n<msg><appmsg", "wxid_bob:\n<msg><appmsg><type>57</type></appmsg></msg>"])
def test_unreadable_quote_data_is_an_all_null_quote_and_a_failure(env, content):
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, content)
    message, failures = env.message(1)
    assert message["quoted"] == {"author": None, "time": None, "text": None, "is_self": None}
    assert len(failures) == 1 and f"{GROUP} id=1" in failures[0]


@pytest.mark.parametrize(("damage", "problem", "changed"), [
    ({"ref_type": 49, "content": "<msg><broken"}, "content", {"text": APP}),
    ({"ref_type": 49, "content": "<msg><other/></msg>"}, "content", {"text": APP}),
    ({"ref_type": 49, "content": "<!DOCTYPE msg><msg><appmsg/></msg>"}, "content", {"text": APP}),
    ({"ref_type": "text"}, "type", {}),
    ({"ref_type": "text", "content": "<msg><img/></msg>"}, "type", {"text": QUOTED_MESSAGE}),
    ({"createtime": "yesterday"}, "createtime", {"time": None}),
    ({"svrid": "unreadable"}, "svrid", {}),
])
def test_unreadable_part_of_a_quote_is_a_failure_and_the_rest_is_kept(env, damage, problem, changed):
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(**damage))
    message, failures = env.message(1)
    readable = {"author": "Alice Example", "time": iso(TS - 5), "text": "Shall we ship today?", "is_self": False}
    assert message["quoted"] == {**readable, **changed}
    assert len(failures) == 1
    assert f"{GROUP} id=1" in failures[0] and f"quoted {problem} " in failures[0]


@pytest.mark.parametrize("svrid", ["0", ""])
def test_quote_without_a_server_id_is_not_matched_to_an_unrelated_message(env, svrid):
    env.add(GROUP_TABLE, 1, 1, "wxid_self:\nUnrelated", sender=3, ts=TS, server_id=0)
    env.add(DM_TABLE, 2, 1, "Unrelated", sender=3, ts=TS, server_id=0)
    env.add(GROUP_TABLE, 3, QUOTE_TYPE, "wxid_bob:\n" + quote_xml(svrid=svrid))
    env.add(DM_TABLE, 4, QUOTE_TYPE, quote_xml(svrid=svrid), sender=1)

    out = env.run("recent", "--since", "2026-01-01")

    assert out["failures"] == []
    quoted = {m["id"]: m["quoted"] for m in out["messages"]}
    kept = {"time": iso(TS - 5), "text": "Shall we ship today?"}
    assert quoted[3] == {"author": "Alice Example", "is_self": False, **kept}
    assert quoted[4] == {"author": None, "is_self": None, **kept}


def test_group_quote_without_a_sender_prefix(env):
    """The quoted words contain a colon and a line break, which must not be taken for the sender prefix."""
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, quote_xml("Agenda:\nfirst item"))
    message, failures = env.message(1)
    assert failures == []
    assert message["quoted"]["text"] == "Agenda:\nfirst item"


@pytest.mark.parametrize(("source", "self_id", "expected"), [
    (msgsource("wxid_self"), "wxid_self", (True, False)),
    (msgsource(",wxid_alice, wxid_self,"), "wxid_self", (True, False)),
    ("<msgsource><atuserlist>wxid_alice,wxid_self</atuserlist></msgsource>", "wxid_self", (True, False)),
    (msgsource("wxid_selfish"), "wxid_self", (False, False)),
    (msgsource("notify@all"), "wxid_self", (False, True)),
    (msgsource("announcement@all"), "wxid_self", (False, True)),
    (msgsource("notify@all,wxid_self"), "wxid_self", (True, True)),
    (msgsource(""), "wxid_self", (False, False)),
    ("<msgsource><silence>1</silence></msgsource>", "", (False, False)),
    ("<sec_msg_node><uuid>1</uuid></sec_msg_node>", "wxid_self", (False, False)),
    ("plain text", "wxid_self", (False, False)),
    ("", "", (False, False)),
    (msgsource("wxid_alice"), "", (None, False)),
    (msgsource("notify@all"), "", (False, True)),
])
@pytest.mark.parametrize("compressed", [False, True])
def test_mentions(env, source, self_id, expected, compressed):
    env.self_id = self_id
    stored = {"source": zstandard.ZstdCompressor().compress(source.encode()), "source_ct": 4} if compressed else {"source": source}
    env.add(GROUP_TABLE, 1, 1, "wxid_bob:\n@Someone hello", **stored)
    message, failures = env.message(1)
    assert failures == []
    assert (message["mentions_me"], message["mentions_all"]) == expected


@pytest.mark.parametrize("stored", [
    {"source": b"not zstd", "source_ct": 4},
    {"source": "<msgsource><atuserlist>wxid_self</msgsource>"},
])
def test_undecodable_mention_data_is_reported_and_the_message_kept(env, stored):
    env.add(GROUP_TABLE, 1, 1, "wxid_bob:\nhello", **stored)
    message, failures = env.message(1)
    assert message["text"] == "hello"
    assert (message["mentions_me"], message["mentions_all"]) == (None, None)
    assert len(failures) == 1 and f"{GROUP} id=1" in failures[0]


def test_unknown_own_identity_leaves_quote_ownership_unknown(env):
    env.self_id = ""
    env.add(GROUP_TABLE, 1, QUOTE_TYPE, "wxid_bob:\n" + quote_xml())
    quoted = env.message(1)[0]["quoted"]
    assert (quoted["author"], quoted["is_self"]) == ("Alice Example", None)
