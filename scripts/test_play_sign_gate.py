import json
import os
import tempfile
import unittest

import play_sign_gate as g


def gs(clients):
    return {"client": [{"client_info": {"android_client_info": {"package_name": p}},
                        "oauth_client": [{"client_type": 1, "android_info": {"certificate_hash": h}} for h in hs]
                        + [{"client_type": 3}]} for p, hs in clients.items()]}


class T(unittest.TestCase):
    def files(self, *docs):
        d = tempfile.mkdtemp()
        out = []
        for i, doc in enumerate(docs):
            p = os.path.join(d, f"{i}.json")
            with open(p, "w") as f:
                json.dump(doc, f)
            out.append(p)
        return out

    def test_registered_merges_files_and_normalises(self):
        r = g.registered_sha1s(self.files(gs({"a.b": ["AB:CD"]}), gs({"a.b": ["ef01"], "c.d": []})))
        self.assertEqual(r, {"a.b": {"abcd", "ef01"}, "c.d": set()})

    def test_upload_key_only_fails(self):  # the Japa QA case of 22 Dec
        ok, line = g.verdict("com.orgorbit.japaqa", (2003, "56008313", "x"), {"d220c60c"})
        self.assertFalse(ok)
        self.assertIn("Play signs with SHA-1 56008313", line)

    def test_play_key_registered_passes(self):
        self.assertTrue(g.verdict("p", (1, "abc", "x"), {"abc", "d220"})[0])

    def test_no_bundle_is_pending(self):
        ok, line = g.verdict("com.dealsdoor.qa", None, set())
        self.assertTrue(ok)
        self.assertTrue(line.startswith("PENDING"))

    def test_unreadable_cert_fails(self):
        self.assertFalse(g.verdict("p", (1, "", ""), {"abc"})[0])


if __name__ == "__main__":
    unittest.main()
