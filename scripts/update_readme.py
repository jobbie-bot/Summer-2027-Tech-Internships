#!/usr/bin/env python3
"""Rebuild README.md from Jobbie's public internships and 2027 new grad feeds.

Standard library only. Designed to be run by a scheduled GitHub Action:

* fetches https://api.jobbie.bot/public/internships.json and
  https://api.jobbie.bot/public/new-grad.json with a descriptive User-Agent
  and, when previous ETags are on disk, If-None-Match headers;
* if both feeds answer 304 Not Modified, prints why and exits 0 WITHOUT
  touching README.md; if only one feed changed (200 while the other answered
  304), re-fetches the unchanged feed cleanly so both sections stay complete;
* on a network error, a non-200 status, a malformed body or an empty feed,
  prints why and exits 0 WITHOUT touching README.md, so an upstream hiccup
  never fails the workflow or blanks either list;
* otherwise renders all tables, writes README.md only when the rendered text
  differs from what is on disk, and stores the new ETags.

Run it against local fixtures to check the rendering without the network:

    python3 -I scripts/update_readme.py --from fixtures/sample.json \
        --new-grad-from fixtures/new_grad_sample.json --readme /tmp/README.md
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "https://api.jobbie.bot/public/internships.json"
DEFAULT_NEW_GRAD_URL = "https://api.jobbie.bot/public/new-grad.json"
REPO_URL = "https://github.com/jobbie-bot/Summer-2027-Tech-Internships"
NEW_GRAD_REPO_URL = "https://github.com/jobbie-bot/2027-New-Grad-Tech-Roles"
# Images in table cells are addressed absolutely: GitHub renders the README
# in light and dark themes, and a black mark disappears on dark, so each image
# is a <picture> with a variant per theme.
ASSET_URL = "https://raw.githubusercontent.com/jobbie-bot/Summer-2027-Tech-Internships/main/assets/"
USER_AGENT = f"jobbie-internships-readme/1.1 (+{REPO_URL})"
JOBBIE_URL_PREFIX = "https://jobbie.bot/"
# getajob.now is Jobbie's short, memorable domain; it redirects to jobbie.bot
# keeping both the path and the query string, so every CTA goes through it.
CTA_BASE = "https://getajob.now/"
UTM = "utm_source=github&utm_medium=readme&utm_campaign=internships_list"
# Landing page CTAs; utm_content says which one was clicked.
CTA_URL = CTA_BASE + "?" + UTM + "&utm_content={where}"
# The Apply button: sign up with the job remembered, so it is waiting in the
# new account's saved jobs (the app saves it once the account exists).
APPLY_URL = CTA_BASE + "register?job={id}&" + UTM + "&utm_content={utm_content}"
PUBLIC_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TIMEOUT_SECONDS = 30
# Bump whenever the filter or the rendered layout changes, so the next run
# re-renders even if the feeds' ETags have not moved.
RENDER_VERSION = "9"
# GitHub refuses to render or truncates Markdown files past 512 KiB (524,288 bytes).
# Keep README.md comfortably below that ceiling while writing complete overflow
# listings when combined feeds exceed the single-file budget.
MAX_README_BYTES = 450_000

# Each title is put in exactly one section, tech first. A title that names a
# technical discipline outright (STRONG_TECH) is tech whatever else it says;
# one that only hints at it (TECH_HINT) is tech unless it also names a plainly
# non-technical field ("Social Media Analytics Intern" is a marketing intern).
STRONG_TECH = re.compile(
    r"software|engineer|developer|programm|data scien|data engineer|data analy|"
    r"machine learning|\bml\b|\bai\b|artificial intelligence|\bnlp\b|computer vision|"
    r"security|cyber|hardware|firmware|embedded|fpga|asic|silicon|\bsoc\b|\bcpu\b|\bgpu\b|"
    r"risc|chip|semiconductor|quant|devops|\bsre\b|site reliability|cloud|infrastructure|"
    r"backend|back-end|frontend|front-end|full[- ]?stack|\bios\b|android|web dev|"
    r"information technology|information systems|network|robotic|autonom|computer|"
    r"electrical|electronic|mechatronic|controls|signal|\brf\b|wireless|database|sql|python|java|"
    r"test engineer|validation engineer|verification|sales engineer|technical program|\btpm\b|"
    r"game dev|application development|research scientist|statistic|simulation|\bgis\b|compiler|perception|desktop support|"
    r"web design|tableau|product manag|product design|forward deployed|\bfde\b|\bamts\b|\bswe\b|\bsde\b|"
    r"technology development|\btdp\b|computational scientist",
    re.I,
)
TECH_HINT = re.compile(
    r"\bdata\b|analytics|\bbi\b|business intelligence|platform|mobile|\bux\b|\bui\b|"
    r"product design|\bit\b|systems|technology|technical|\btech\b|modeling|\bqa\b|solutions|game",
    re.I,
)
NON_TECH = re.compile(
    r"marketing|communications|\bpr\b|public relations|brand|social media|content creat|"
    r"clinical|nurs|pharm|medical|patient|therap|counsel|social work|behavior|"
    r"accounting|audit|\btax\b|finance|financial|underwrit|actuar|claims?\b|"
    r"\bhr\b|human resources|recruit|talent|people ops|payroll|"
    r"legal|paralegal|compliance|contracts?\b|procurement|purchasing|"
    r"sales|account manage|customer success|customer service|retail|merchandis|"
    r"leasing|real estate|property|construction|facilities|"
    r"supply chain|logistics|warehouse|operations|project management|program management|"
    r"event|hospitality|culinary|food|tour|sustainability|environmental|"
    r"teach|education|curriculum|admissions|student affairs|"
    r"graphic design|video|photograph|journalis|editorial|copywrit|"
    r"strategy|consult|business development|business analyst|business operations|"
    r"skillbridge|insurance|banking|wealth|investment|equity research|investor|"
    r"chemistry|biology|material science|\blab\b|laboratory|protein|cell line|quality technician|metrology|"
    r"formulation|drug|genomic|hair care",
    re.I,
)


def is_tech(title: str) -> bool:
    if STRONG_TECH.search(title):
        return True
    return bool(TECH_HINT.search(title)) and not NON_TECH.search(title)


MARKETING = re.compile(
    r"marketing|brand|communications|public relations|\bpr\b|advertis|social media|social content|"
    r"content|media|video|photo|graphic|creative|design|broadcast|journalis|editorial|copywrit|"
    r"merchandis|ecommerce|e-commerce|growth",
    re.I,
)
FINANCE = re.compile(
    r"financ|accounting|audit|\btax\b|banking|investment|equity research|fp&a|underwrit|actuar|"
    r"billing|treasury",
    re.I,
)
SCIENCE_HEALTH = re.compile(
    r"clinical|nurs|pharm|medical|medicine|patient|therap|counsel|social work|behavior|health|"
    r"case management|science|scientist|chemi|biolog|bioinformatic|bioprocess|biotech|genomic|"
    r"molecular|protein|cell\b|cell line|drug|formulation|analytical|\blab\b|laboratory|"
    r"regulatory|r&d|research|optic|physics|environmental|energy|sustainability|ecolog|"
    r"neuro|immunolog|physiolog|in vivo|toxicolog|quality|metrology",
    re.I,
)
BUSINESS = re.compile(
    r"invest|wealth|capital|insurance|claims?\b|risk|credit|economic|consult|strategy|business|"
    r"operations|supply chain|logistics|procurement|purchasing|project|program|product|"
    r"sales|account|partnership|customer|commercial|real estate|leasing|property|retail|"
    r"analyst|management|trainee|rotational",
    re.I,
)

# (key, short name for the in-section CTA, heading, blurb).
# Internship headings keep their exact anchors so existing deep links resolve.
SECTIONS = [
    ("tech", "tech", "Software Engineering, Data & Tech Internships",
     "Software engineering (SWE), data science, machine learning / AI, cybersecurity, "
     "hardware, IT, quant and product roles."),
    ("business", "finance & business", "Finance, Business & Operations Internships",
     "Investment banking, accounting, consulting, sales, supply chain, operations and "
     "product / project management roles."),
    ("marketing", "marketing & design", "Marketing, Media & Design Internships",
     "Marketing, communications, PR, social media, content, video, photo and design roles."),
    ("science", "science & healthcare", "Science, Healthcare & Research Internships",
     "Research, R&D, biotech, pharmacy, clinical, healthcare, environmental and "
     "lab-science roles."),
    ("other", "", "More Internships: HR, Legal, Education, Government & Nonprofit",
     "Everything else: people & HR, legal, policy, education, community and nonprofit roles."),
]

NEW_GRAD_SECTIONS = [
    ("tech", "tech", "Software Engineering, AI/ML, Data & Tech 2027 New Grad Roles",
     "Full-time 2027 new grad roles in software engineering (SWE), AI/ML, data science, "
     "cybersecurity, hardware, robotics, quant, cloud, IT and product."),
    ("business", "finance & business", "Finance, Business & Operations 2027 New Grad Roles",
     "Full-time 2027 new grad roles in banking, finance, accounting, consulting, rotational "
     "programs, sales, supply chain, operations and strategy."),
    ("marketing", "marketing & design", "Marketing, Media & Design 2027 New Grad Roles",
     "Full-time 2027 new grad roles in marketing, brand, communications, content, media and design."),
    ("science", "science & research", "Science, Biotech & Research 2027 New Grad Roles",
     "Full-time 2027 new grad roles in R&D, biotech, pharma, environmental, materials and lab science."),
    ("other", "", "More 2027 New Grad Roles: HR, Legal, Policy & Other",
     "Everything else: people & HR, recruiting, legal, policy, community and nonprofit new grad roles."),
]


def category(title: str) -> str:
    if is_tech(title):
        return "tech"
    if MARKETING.search(title):
        return "marketing"
    if FINANCE.search(title):
        return "business"
    if SCIENCE_HEALTH.search(title):
        return "science"
    if BUSINESS.search(title):
        return "business"
    return "other"


def github_anchor(heading: str) -> str:
    """The id GitHub gives a Markdown heading, so the contents links resolve."""
    slug = re.sub(r"[^\w\- ]", "", heading.lower())
    return slug.replace(" ", "-")


def cta_url(where: str) -> str:
    return CTA_URL.format(where=where)


HEADER = """<p align="center">
  <a href="{cta_logo}">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/jobbie-lockup-on-dark.png">
      <img src="assets/jobbie-lockup.png" alt="Jobbie: AI that applies to jobs for you" width="170">
    </picture>
  </a>
</p>

<h1 align="center">Summer 2027 Internships &amp; 2027 New Grad Roles</h1>

<p align="center">
  {subtitle}<br>
  Updated every 6 hours. Every row links to the real posting on the employer's own careers site.
</p>

<p align="center">
  <a href="{cta_hero}">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/cta-on-dark.svg">
      <img src="assets/cta.svg" alt="Apply to every internship and 2027 new grad role with Jobbie" height="48">
    </picture>
  </a>
  <br>
  <sub>Free to start at <a href="{cta_hero_text}"><b>getajob.now</b></a>. Jobbie tailors your resume and submits the applications for you.</sub>
</p>

<p align="center">
  <sub>⭐ <b>Star this repo</b> for the whole 2027 recruiting season · 🎓 Looking only for 2027 New Grad roles? See our dedicated repo: <a href="{new_grad_repo}"><b>2027-New-Grad-Tech-Roles</b></a>.</sub>
</p>

## Contents

{toc}
- [Apply to all of these in one click](#apply-to-all-of-these-in-one-click)
- [Dedicated 2027 New Grad Repo (`2027-New-Grad-Tech-Roles`)]({new_grad_repo})
- [FAQ](#faq)

## Apply to all of these in one click

Applying to internships and 2027 new grad roles is a numbers game, and every application
means re-typing the same resume into another Workday form. [**Jobbie**]({cta_about}) is an
AI job-search agent that does it for you:

1. **Tell it what you want:** roles, locations, pay, start date.
2. **It finds matches** across Greenhouse, Lever, Workday, Ashby, Workable and more,
   including every posting on this list.
3. **It applies for you:** tailors your resume to each posting, answers the application
   questions and submits on the employer's own careers site.
4. **You get the interviews:** invitations and offers land in one inbox, and Autopilot
   keeps applying while you sleep.

**👉 [Start applying at getajob.now]({cta_about_button})**, or press the **Apply** button
on any row below: it creates your account with that posting already saved.

"""

SECTION_CTA = (
    "\n> 💡 **Don't fill these out one by one.** "
    "[Let Jobbie apply to every {short}internship for you →]({url})\n"
)

NEW_GRAD_SECTION_CTA = (
    "\n> 💡 **Don't fill these out one by one.** "
    "[Let Jobbie apply to every {short}2027 new grad role for you →]({url})\n"
)

NEW_GRAD_INTRO = """---

## 2027 New Grad Roles

Full-time **Class of 2027** new grad, university graduate, early-career and rotational
development program postings across the US — **{count} open.**

> 🎓 **Want a dedicated 2027 New Grad repository?** Star and track our standalone repo at
> **[jobbie-bot/2027-New-Grad-Tech-Roles]({new_grad_repo})**.

"""

FOOTER = """
---

## FAQ

**When do Summer 2027 internships and 2027 new grad roles open?**
Big tech, quant firms, defense primes and banks start posting Summer 2027 internships and
Class of 2027 full-time new grad roles in summer and fall 2026, and most roles fill on a
rolling basis, so applying early matters. New postings land here within hours:
[star the repo]({repo}) (and our dedicated [2027 New Grad repo]({new_grad_repo})) and check
back often.

**How often is this list updated?**
Every 6 hours, automatically, from Jobbie's live auto-apply feeds. Nothing is hand-edited
and filled or expired postings drop off on their own.

**Which roles are included?**
Live US internships and co-ops for Summer 2027 and Fall 2026 **plus** full-time US 2027 new
grad, university graduate, early-career and rotational program roles across tech (software
engineering, data, AI/ML, cybersecurity, hardware, robotics, IT, quant), finance and
business, marketing and design, science and research, and more.

**How can I apply to more roles faster?**
Use [Jobbie]({cta_faq}). It tailors your resume to each posting and submits applications for
you on the employer's own site, so you can apply to every relevant internship and 2027 new
grad role here in minutes instead of weeks.

**I spotted a problem with a row.**
Open an issue and include the link.

---

<p align="center">
  <a href="{cta_footer}"><b>Get hired faster: let Jobbie apply for you at getajob.now →</b></a>
</p>

Last refreshed: **{refreshed}** · {counts_summary} · Powered by [Jobbie]({cta_powered})

Want this data for your own project? Both feeds are public:
- Internships: `{intern_url}`
- 2027 New Grad: `{new_grad_url}`

(JSON, cached for 10 minutes, supports `ETag` / `If-None-Match`, rate-limited to
30 requests per minute per IP, please send a descriptive `User-Agent`).
"""

TABLE_HEAD = "| Company | Role | Location | Posted | Link | Apply with Jobbie |\n|---|---|---|---|---|:---:|\n"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def fetch(url: str, etag: str | None) -> tuple[int, bytes, str | None]:
    """GET a feed. Returns (status, body, etag). Raises on transport errors."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read(), resp.headers.get("ETag")
    except urllib.error.HTTPError as err:
        return err.code, b"", err.headers.get("ETag") if err.headers else None


def escape_cell(text: str) -> str:
    """Make arbitrary text safe inside a Markdown table cell."""
    text = " ".join(str(text or "").split())
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def posted_date(value: str) -> str:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError):
        return ""


def clean_jobs(payload: dict, tech_only: bool = False, apply_utm_content: str = "row_apply") -> list[dict]:
    """Keep only well-formed rows that link to jobbie.bot, each tagged with its section."""
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("payload has no 'jobs' list")
    out = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        url = str(job.get("url", "")).strip()
        title = str(job.get("title", "")).strip()
        company = str(job.get("company", "")).strip()
        if not (url.startswith(JOBBIE_URL_PREFIX) and title and company):
            continue
        row = dict(job)
        apply_url = str(row.get("apply_url", "")).strip()
        row["_job_url"] = apply_url if apply_url.startswith("https://") else url
        job_id = str(row.get("id", "")).strip().lower()
        row["_apply_url"] = (
            APPLY_URL.format(id=job_id, utm_content=apply_utm_content)
            if PUBLIC_ID.match(job_id)
            else url
        )
        row["_category"] = category(title)
        if tech_only and row["_category"] != "tech":
            continue
        out.append(row)
    return out


def render_row(job: dict) -> str:
    salary = str(job.get("salary", "")).strip()
    if not any(ch.isdigit() for ch in salary):
        salary = ""
    role = escape_cell(job["title"])
    if salary:
        role += f" · {escape_cell(salary)}"
    apply_cell = f'<a href="{job["_apply_url"]}"><img src="assets/apply-badge.svg" height="24" alt="Apply"></a>'
    return "| {company} | {role} | {location} | {posted} | [Listing]({link}) | {apply} |".format(
        company=escape_cell(job["company"]),
        role=role,
        location=escape_cell(job.get("location", "")) or "—",
        posted=posted_date(job.get("posted_at", "")) or "—",
        link=job["_job_url"],
        apply=apply_cell,
    )


def _render_once(
    intern_payload: dict,
    intern_jobs: list[dict],
    intern_total: int,
    intern_url: str,
    new_grad_payload: dict | None,
    new_grad_jobs: list[dict],
    new_grad_total: int,
    new_grad_url: str,
) -> str:
    intern_groups = {key: [] for key, *_ in SECTIONS}
    for job in intern_jobs:
        intern_groups[job["_category"]].append(job)

    ng_groups = {key: [] for key, *_ in NEW_GRAD_SECTIONS}
    for job in new_grad_jobs:
        ng_groups[job["_category"]].append(job)

    toc: list[str] = []
    body: list[str] = []

    if intern_jobs:
        for key, short, heading, blurb in SECTIONS:
            rows = intern_groups[key]
            if not rows:
                continue
            toc.append(f"- [{heading}](#{github_anchor(heading)}) ({len(rows)})")
            body.append(f"## {heading}\n\n{blurb} **{len(rows)} open.**\n")
            body.append(SECTION_CTA.format(short=f"{short} " if short else "", url=cta_url(f"section_{key}")))
            body.append("\n" + TABLE_HEAD + "\n".join(render_row(job) for job in rows) + "\n\n")
        if len(intern_jobs) < intern_total:
            body.append(
                f"> 📌 Showing the **{len(intern_jobs)} newest** of **{intern_total}** open US internships "
                f"to keep this README fast and untruncated on GitHub — see "
                f"**[all {intern_total} internships in INTERNSHIPS_ALL.md →](INTERNSHIPS_ALL.md)**.\n\n"
            )

    if new_grad_jobs:
        ng_toc_label = (
            f"{len(new_grad_jobs)} newest of {new_grad_total}"
            if len(new_grad_jobs) < new_grad_total
            else str(len(new_grad_jobs))
        )
        toc.append(f"- **[2027 New Grad Roles](#2027-new-grad-roles)** ({ng_toc_label})")
        body.append(NEW_GRAD_INTRO.format(count=new_grad_total, new_grad_repo=NEW_GRAD_REPO_URL))
        for key, short, heading, blurb in NEW_GRAD_SECTIONS:
            rows = ng_groups[key]
            if not rows:
                continue
            toc.append(f"  - [{heading}](#{github_anchor(heading)}) ({len(rows)})")
            body.append(f"### {heading}\n\n{blurb} **{len(rows)} open.**\n")
            body.append(
                NEW_GRAD_SECTION_CTA.format(
                    short=f"{short} " if short else "",
                    url=cta_url(f"section_new_grad_{key}"),
                )
            )
            body.append("\n" + TABLE_HEAD + "\n".join(render_row(job) for job in rows) + "\n\n")
        if len(new_grad_jobs) < new_grad_total:
            body.append(
                f"> 🎓 Showing the **{len(new_grad_jobs)} newest** of **{new_grad_total}** open US 2027 new grad roles "
                f"inline — see **all {new_grad_total} roles** in our dedicated repo "
                f"**[jobbie-bot/2027-New-Grad-Tech-Roles →]({NEW_GRAD_REPO_URL})**.\n\n"
            )

    if intern_total and new_grad_total:
        subtitle = (
            f"<b>{intern_total} open US internships</b> and "
            f"<b>{new_grad_total} open US 2027 new grad roles</b> in software engineering, "
            "data science, AI/ML, finance, marketing, design, research and more, newest first."
        )
        counts_summary = (
            f"{intern_total + new_grad_total} postings "
            f"({intern_total} internships · {new_grad_total} 2027 new grad)"
        )
    elif new_grad_total:
        subtitle = (
            f"<b>{new_grad_total} open US 2027 new grad roles</b> in software engineering, "
            "data science, AI/ML, finance, marketing, design, research and more, newest first."
        )
        counts_summary = f"{new_grad_total} postings"
    else:
        subtitle = (
            f"<b>{intern_total} open US internships</b> in software engineering, "
            "data science, AI/ML, finance, marketing, design, research and more, newest first."
        )
        counts_summary = f"{intern_total} postings"

    timestamps = [
        ts
        for ts in (
            (intern_payload or {}).get("generated_at"),
            (new_grad_payload or {}).get("generated_at"),
        )
        if ts
    ]
    refreshed = max(timestamps) if timestamps else dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    header = HEADER.format(
        subtitle=subtitle,
        toc="\n".join(toc),
        new_grad_repo=NEW_GRAD_REPO_URL,
        cta_logo=cta_url("logo"),
        cta_hero=cta_url("hero_button"),
        cta_hero_text=cta_url("hero_text"),
        cta_about=cta_url("about"),
        cta_about_button=cta_url("about_button"),
    )
    footer = FOOTER.format(
        refreshed=refreshed,
        counts_summary=counts_summary,
        intern_url=intern_url,
        new_grad_url=new_grad_url,
        repo=REPO_URL,
        new_grad_repo=NEW_GRAD_REPO_URL,
        cta_faq=cta_url("faq"),
        cta_footer=cta_url("footer"),
        cta_powered=cta_url("powered_by"),
    )
    return header + "".join(body) + footer


def render(
    intern_payload: dict,
    intern_jobs: list[dict],
    intern_url: str,
    new_grad_payload: dict | None = None,
    new_grad_jobs: list[dict] | None = None,
    new_grad_url: str = DEFAULT_NEW_GRAD_URL,
    max_bytes: int = MAX_README_BYTES,
) -> str:
    """Render README.md within GitHub's 512 KiB rendering ceiling, keeping a balanced split when both feeds are large."""
    new_grad_jobs = new_grad_jobs or []
    i_total = len(intern_jobs)
    ng_total = len(new_grad_jobs)
    full = _render_once(
        intern_payload, intern_jobs, i_total, intern_url,
        new_grad_payload, new_grad_jobs, ng_total, new_grad_url,
    )
    if len(full.encode("utf-8")) <= max_bytes:
        return full

    # Binary-search total inline rows (weighted ~60% internships / 40% new grad when both present)
    # so README.md always renders both full internship AND 2027 new grad tables cleanly under 450 KB.
    total = i_total + ng_total
    lo, hi = 2, total
    best = _render_once(
        intern_payload, intern_jobs[: min(1, i_total)], i_total, intern_url,
        new_grad_payload, new_grad_jobs[: min(1, ng_total)], ng_total, new_grad_url,
    )
    while lo <= hi:
        mid = (lo + hi) // 2
        if i_total and ng_total:
            i_n = min(i_total, max(1, int(mid * 0.6)))
            ng_n = min(ng_total, max(1, mid - i_n))
            if i_n + ng_n < mid:
                if i_n < i_total:
                    i_n = min(i_total, mid - ng_n)
                elif ng_n < ng_total:
                    ng_n = min(ng_total, mid - i_n)
        elif i_total:
            i_n, ng_n = min(i_total, mid), 0
        else:
            i_n, ng_n = 0, min(ng_total, mid)
        cand = _render_once(
            intern_payload, intern_jobs[:i_n], i_total, intern_url,
            new_grad_payload, new_grad_jobs[:ng_n], ng_total, new_grad_url,
        )
        if len(cand.encode("utf-8")) <= max_bytes:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def render_internships_full(intern_payload: dict, intern_jobs: list[dict], intern_url: str) -> str:
    """Render the full internships archive page (INTERNSHIPS_ALL.md), always under 450 KB."""
    return render(
        intern_payload, intern_jobs, intern_url,
        new_grad_payload=None, new_grad_jobs=[], new_grad_url=DEFAULT_NEW_GRAD_URL,
        max_bytes=MAX_README_BYTES,
    )


def read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def load_stored_etag(path: str) -> str | None:
    stored = (read_text(path) or "").strip().split(" ", 1)
    if len(stored) == 2 and stored[0] == RENDER_VERSION:
        return stored[1]
    return None


def parse_feed(body: bytes, tech_only: bool, apply_utm_content: str) -> tuple[dict, list[dict]]:
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("payload is not a JSON object")
    jobs = clean_jobs(payload, tech_only=tech_only, apply_utm_content=apply_utm_content)
    return payload, jobs


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=DEFAULT_URL, help="internships feed URL (default: %(default)s)")
    ap.add_argument("--new-grad-url", default=DEFAULT_NEW_GRAD_URL, help="2027 new grad feed URL (default: %(default)s)")
    ap.add_argument("--from", dest="fixture", help="read the internships payload from this JSON file instead of the network")
    ap.add_argument("--new-grad-from", dest="new_grad_fixture", help="read the 2027 new grad payload from this JSON file instead of the network")
    ap.add_argument("--readme", default="README.md", help="file to (re)write (default: %(default)s)")
    ap.add_argument("--etag-file", default=".cache/etag", help="where the internships ETag is stored (default: %(default)s)")
    ap.add_argument("--new-grad-etag-file", default=".cache/etag-new-grad", help="where the 2027 new grad ETag is stored (default: %(default)s)")
    ap.add_argument("--allow-empty", action="store_true", help="write the README even when a feed lists zero jobs")
    ap.add_argument("--tech-only", action="store_true", help="list only the tech sections, not every role")
    args = ap.parse_args(argv)

    intern_etag_out: str | None = None
    ng_etag_out: str | None = None
    offline = bool(args.fixture or args.new_grad_fixture)

    if offline:
        intern_body = None
        ng_body = None
        if args.fixture:
            with open(args.fixture, encoding="utf-8") as fh:
                intern_body = fh.read().encode("utf-8")
        if args.new_grad_fixture:
            with open(args.new_grad_fixture, encoding="utf-8") as fh:
                ng_body = fh.read().encode("utf-8")
    else:
        stored_intern = load_stored_etag(args.etag_file)
        stored_ng = load_stored_etag(args.new_grad_etag_file)
        try:
            i_status, intern_body, intern_etag_out = fetch(args.url, stored_intern)
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            log(f"skip: could not reach {args.url}: {err}")
            return 0
        try:
            ng_status, ng_body, ng_etag_out = fetch(args.new_grad_url, stored_ng)
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            log(f"skip: could not reach {args.new_grad_url}: {err}")
            return 0

        if i_status == 304 and ng_status == 304:
            log("skip: feeds unchanged (304 Not Modified)")
            return 0
        if i_status not in (200, 304):
            log(f"skip: internships feed answered HTTP {i_status}")
            return 0
        if ng_status not in (200, 304):
            log(f"skip: 2027 new grad feed answered HTTP {ng_status}")
            return 0

        # If only one feed changed while the other answered 304, re-fetch the
        # unchanged feed unconditionally so both sections stay complete.
        if i_status == 304:
            try:
                i_status, intern_body, intern_etag_out = fetch(args.url, None)
            except (urllib.error.URLError, OSError, TimeoutError) as err:
                log(f"skip: could not re-fetch {args.url}: {err}")
                return 0
            if i_status != 200:
                log(f"skip: internships re-fetch answered HTTP {i_status}")
                return 0
        if ng_status == 304:
            try:
                ng_status, ng_body, ng_etag_out = fetch(args.new_grad_url, None)
            except (urllib.error.URLError, OSError, TimeoutError) as err:
                log(f"skip: could not re-fetch {args.new_grad_url}: {err}")
                return 0
            if ng_status != 200:
                log(f"skip: 2027 new grad re-fetch answered HTTP {ng_status}")
                return 0

    intern_payload: dict = {}
    intern_jobs: list[dict] = []
    if intern_body is not None:
        try:
            intern_payload, intern_jobs = parse_feed(intern_body, args.tech_only, "row_apply")
        except (ValueError, UnicodeDecodeError) as err:
            log(f"skip: internships feed body is malformed: {err}")
            return 0

    ng_payload: dict = {}
    ng_jobs: list[dict] = []
    if ng_body is not None:
        try:
            ng_payload, ng_jobs = parse_feed(ng_body, args.tech_only, "row_apply_new_grad")
        except (ValueError, UnicodeDecodeError) as err:
            log(f"skip: 2027 new grad feed body is malformed: {err}")
            return 0

    if not offline and not args.allow_empty:
        if not intern_jobs:
            log("skip: internships feed listed no usable jobs; keeping the current README")
            return 0
        if not ng_jobs:
            log("skip: 2027 new grad feed listed no usable jobs; keeping the current README")
            return 0
    elif offline and not args.allow_empty and not (intern_jobs or ng_jobs):
        log("skip: fixtures listed no usable jobs; keeping the current README")
        return 0

    text = render(
        intern_payload,
        intern_jobs,
        args.url,
        new_grad_payload=ng_payload,
        new_grad_jobs=ng_jobs,
        new_grad_url=args.new_grad_url,
    )
    total = len(intern_jobs) + len(ng_jobs)
    if read_text(args.readme) == text:
        log(f"no change: {total} postings ({len(intern_jobs)} internships, {len(ng_jobs)} 2027 new grad), README already current")
    else:
        write_text(args.readme, text)
        log(f"wrote {args.readme}: {total} postings ({len(intern_jobs)} internships, {len(ng_jobs)} 2027 new grad, {len(text.encode('utf-8')):,} bytes)")
    if intern_jobs and "INTERNSHIPS_ALL.md" in text:
        full_intern_path = os.path.join(os.path.dirname(args.readme) or ".", "INTERNSHIPS_ALL.md")
        full_intern_text = render_internships_full(intern_payload, intern_jobs, args.url)
        if read_text(full_intern_path) != full_intern_text:
            write_text(full_intern_path, full_intern_text)
            log(f"wrote {full_intern_path}: {len(intern_jobs)} internships ({len(full_intern_text.encode('utf-8')):,} bytes)")
    if intern_etag_out:
        write_text(args.etag_file, RENDER_VERSION + " " + intern_etag_out.strip() + "\n")
    if ng_etag_out:
        write_text(args.new_grad_etag_file, RENDER_VERSION + " " + ng_etag_out.strip() + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
