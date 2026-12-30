#!/usr/bin/env python3
"""Unit tests for scripts/update_readme.py (dual internships + 2027 new grad feeds)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import update_readme as ur


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INTERN_FIXTURE = os.path.join(REPO_ROOT, "fixtures", "sample.json")
NEW_GRAD_FIXTURE = os.path.join(REPO_ROOT, "fixtures", "new_grad_sample.json")


class UpdateReadmeTests(unittest.TestCase):
    def test_dual_fixture_offline_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            readme = os.path.join(tmp, "README.md")
            rc = ur.main([
                "--from", INTERN_FIXTURE,
                "--new-grad-from", NEW_GRAD_FIXTURE,
                "--readme", readme,
            ])
            self.assertEqual(rc, 0)
            content = ur.read_text(readme)
            self.assertIsNotNone(content)
            assert content is not None
            self.assertIn("Summer 2027 Internships &amp; 2027 New Grad Roles", content)
            self.assertIn("<b>3 open US internships</b> and <b>4 open US 2027 new grad roles</b>", content)
            self.assertIn("## Software Engineering, Data & Tech Internships", content)
            self.assertIn("## 2027 New Grad Roles", content)
            self.assertIn("### Software Engineering, AI/ML, Data & Tech 2027 New Grad Roles", content)
            self.assertIn("https://github.com/jobbie-bot/2027-New-Grad-Tech-Roles", content)
            self.assertIn("https://api.jobbie.bot/public/internships.json", content)
            self.assertIn("https://api.jobbie.bot/public/new-grad.json", content)
            # Internship rows use utm_content=row_apply; new grad rows use utm_content=row_apply_new_grad.
            self.assertIn(
                "https://getajob.now/register?job=00000000-0000-4000-8000-000000000001"
                "&utm_source=github&utm_medium=readme&utm_campaign=internships_list&utm_content=row_apply",
                content,
            )
            self.assertIn(
                "https://getajob.now/register?job=20000000-0000-4000-8000-000000000001"
                "&utm_source=github&utm_medium=readme&utm_campaign=internships_list&utm_content=row_apply_new_grad",
                content,
            )
            self.assertNotIn("evil.example", content)

    def test_single_fixture_backwards_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            readme = os.path.join(tmp, "README.md")
            rc = ur.main(["--from", INTERN_FIXTURE, "--readme", readme])
            self.assertEqual(rc, 0)
            content = ur.read_text(readme) or ""
            self.assertIn("<b>3 open US internships</b>", content)
            self.assertNotIn("## 2027 New Grad Roles", content)

    def test_both_304_skips_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            readme = os.path.join(tmp, "README.md")
            etag_i = os.path.join(tmp, "etag")
            etag_ng = os.path.join(tmp, "etag-new-grad")
            ur.write_text(readme, "EXISTING\n")
            ur.write_text(etag_i, f'{ur.RENDER_VERSION} "t1"\n')
            ur.write_text(etag_ng, f'{ur.RENDER_VERSION} "t2"\n')

            with mock.patch.object(ur, "fetch", side_effect=[
                (304, b"", '"t1"'),
                (304, b"", '"t2"'),
            ]) as m:
                rc = ur.main([
                    "--readme", readme,
                    "--etag-file", etag_i,
                    "--new-grad-etag-file", etag_ng,
                ])
                self.assertEqual(rc, 0)
                self.assertEqual(m.call_count, 2)
            self.assertEqual(ur.read_text(readme), "EXISTING\n")

    def test_partial_304_refetches_unchanged_feed_so_both_sections_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            readme = os.path.join(tmp, "README.md")
            etag_i = os.path.join(tmp, "etag")
            etag_ng = os.path.join(tmp, "etag-new-grad")
            ur.write_text(etag_i, f'{ur.RENDER_VERSION} "i1"\n')
            ur.write_text(etag_ng, f'{ur.RENDER_VERSION} "ng1"\n')
            with open(INTERN_FIXTURE, "rb") as fh:
                intern_bytes = fh.read()
            with open(NEW_GRAD_FIXTURE, "rb") as fh:
                ng_bytes = fh.read()

            # Internships unchanged (304), new grad changed (200) -> script re-fetches internships without ETag.
            with mock.patch.object(ur, "fetch", side_effect=[
                (304, b"", '"i1"'),
                (200, ng_bytes, '"ng2"'),
                (200, intern_bytes, '"i1"'),
            ]) as m:
                rc = ur.main([
                    "--readme", readme,
                    "--etag-file", etag_i,
                    "--new-grad-etag-file", etag_ng,
                ])
                self.assertEqual(rc, 0)
                self.assertEqual(m.call_count, 3)
                self.assertEqual(m.call_args_list[2].args, (ur.DEFAULT_URL, None))
            content = ur.read_text(readme) or ""
            self.assertIn("Example Robotics", content)
            self.assertIn("Example Compute", content)
            self.assertEqual(ur.read_text(etag_i), f'{ur.RENDER_VERSION} "i1"\n')
            self.assertEqual(ur.read_text(etag_ng), f'{ur.RENDER_VERSION} "ng2"\n')

    def test_failure_on_either_feed_preserves_existing_readme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            readme = os.path.join(tmp, "README.md")
            etag_i = os.path.join(tmp, "etag")
            etag_ng = os.path.join(tmp, "etag-new-grad")
            ur.write_text(readme, "KEEP ME\n")
            with open(INTERN_FIXTURE, "rb") as fh:
                intern_bytes = fh.read()

            with mock.patch.object(ur, "fetch", side_effect=[
                (200, intern_bytes, '"i2"'),
                (503, b"", None),
            ]):
                rc = ur.main([
                    "--readme", readme,
                    "--etag-file", etag_i,
                    "--new-grad-etag-file", etag_ng,
                ])
                self.assertEqual(rc, 0)
            self.assertEqual(ur.read_text(readme), "KEEP ME\n")

            empty = json.dumps({"generated_at": "2026-12-30T17:00:00Z", "count": 0, "jobs": []}).encode()
            with mock.patch.object(ur, "fetch", side_effect=[
                (200, intern_bytes, '"i2"'),
                (200, empty, '"empty"'),
            ]):
                rc = ur.main([
                    "--readme", readme,
                    "--etag-file", etag_i,
                    "--new-grad-etag-file", etag_ng,
                ])
                self.assertEqual(rc, 0)
            self.assertEqual(ur.read_text(readme), "KEEP ME\n")

    def test_large_dual_feed_stays_under_github_512kb_limit(self) -> None:
        intern_jobs = ur.clean_jobs({
            "jobs": [
                {
                    "id": f"00000000-0000-4000-8000-{i:012d}",
                    "title": f"Software Engineering Intern Summer 2027 - Team {i}",
                    "company": f"Example Corp {i}",
                    "location": "San Francisco, CA",
                    "posted_at": "2026-12-30T12:00:00Z",
                    "url": f"https://jobbie.bot/discover/intern-{i}",
                    "apply_url": f"https://boards.greenhouse.io/example/jobs/{2000000 + i}",
                    "salary": "$90K – $110K/yr",
                }
                for i in range(1000)
            ]
        }, apply_utm_content="row_apply")
        ng_jobs = ur.clean_jobs({
            "jobs": [
                {
                    "id": f"20000000-0000-4000-8000-{i:012d}",
                    "title": f"Software Engineer New Grad 2027 - Team {i}",
                    "company": f"Example Tech {i}",
                    "location": "New York, NY",
                    "posted_at": "2026-12-30T12:00:00Z",
                    "url": f"https://jobbie.bot/discover/ng-{i}",
                    "apply_url": f"https://boards.greenhouse.io/example/jobs/{3000000 + i}",
                    "salary": "$140K – $180K/yr",
                }
                for i in range(1000)
            ]
        }, apply_utm_content="row_apply_new_grad")
        out = ur.render(
            {"generated_at": "2026-12-30T12:00:00Z"}, intern_jobs, ur.DEFAULT_URL,
            new_grad_payload={"generated_at": "2026-12-30T12:00:00Z"},
            new_grad_jobs=ng_jobs, new_grad_url=ur.DEFAULT_NEW_GRAD_URL,
        )
        self.assertLessEqual(len(out.encode("utf-8")), ur.MAX_README_BYTES)
        self.assertIn("## Software Engineering, Data & Tech Internships", out)
        self.assertIn("## 2027 New Grad Roles", out)
        self.assertIn("INTERNSHIPS_ALL.md", out)
        self.assertIn("## FAQ", out)


if __name__ == "__main__":
    unittest.main()
