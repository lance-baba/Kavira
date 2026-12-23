"""Light multi-document retrieval, pagination and source numbering."""
import re
import sqlite3
import unittest
from unittest.mock import patch
from tests import test_env
test_env.activate_test_library()
from app.core import llm, search


class Summary(unittest.TestCase):
    def setUp(self):
        self.g = llm.Gateway(db=object())
        self.g.resolve_provider = lambda: ("offline", [])
        self.g.offline_notice = lambda: ""
        self.r = search.SearchResult("水鸟", "like")
        for i in range(12):
            name = str(i)
            self.r.parents.append(dict(doc_id=name, parent_id=name, title=name,
                                       path=name+".md", content="水鸟记录 [2] " + "鸟"*430 + "末尾"))
            self.r.references.append(search.Reference(i+1,name,name+".md","水鸟",name,name,1))
        self.g.retrieve = lambda q: self.r

    def test_excerpt(self):
        with patch("app.core.collections.trash_ids", return_value={"4"}):
            frames = list(self.g.stream_chat("水鸟"))
        text = "".join(f["content"] for f in frames if f["type"]=="delta")
        refs = frames[0]["refs"]
        self.assertEqual(len(refs), 11)
        self.assertEqual(re.findall(r"\[\^?(\d+)\]", text), [str(r["id"]) for r in refs])
        self.assertEqual(text.count("末尾"), 11)
        self.assertNotIn("4.md", [r["path"] for r in refs])

    def test_diverse(self):
        rows = [(i, {}, {"doc_id":d}, 1) for i,d in enumerate("aaaabcb")]
        self.assertEqual([r[0] for r in search.diverse_rows(rows)], [0,4,5,1,2,3,6])

    def test_literal(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""CREATE TABLE documents(doc_id,title,rel_path,status);
          CREATE TABLE parent_blocks(parent_id,doc_id,content,ord,section_path,source_start_line,source_end_line);""")
        for i in range(24):
            db.execute("INSERT INTO documents VALUES(?,?,?,?)",(str(i),"title",str(i)+".md","success"))
            db.execute("INSERT INTO parent_blocks VALUES(?,?,?,0,'',1,1)",(str(i),str(i),"雨%_天" if i else "雨花天"))
        self.g.db = type("DB",(),dict(query=lambda _,s,p=():db.execute(s,p).fetchall(),
                                      query_one=lambda _,s,p=():db.execute(s,p).fetchone()))()
        self.g.resolve_provider = lambda: self.fail("literal must never call a provider")
        with patch("app.core.collections.trash_ids", return_value={"1"}):
            pages = [list(self.g.stream_chat("雨%_天",mode="literal",offset=n)) for n in (0,20)]
        self.assertEqual([len(p[0]["refs"]) for p in pages],[20,2])
        self.assertEqual(len({r["path"] for p in pages for r in p[0]["refs"]}),22)
        self.assertEqual(pages[0][1]["counts"]["documents"],22)

