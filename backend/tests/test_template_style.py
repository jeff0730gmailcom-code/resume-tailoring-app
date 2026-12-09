"""Uploaded resumes keep the style measured from their own PDF."""
from __future__ import annotations

import sys
from pathlib import Path

import fitz

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.models.schemas import ContactInfo, EducationEntry, ExperienceEntry, SkillCategories, TailoredResumeContent
from app.services.template_style import TemplateStyle, analyze_template_pdf, render_template_style_html


def _write(path: Path, draw) -> None:
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    draw(page)
    document.save(path)
    document.close()


def _resume() -> TailoredResumeContent:
    return TailoredResumeContent(
        contact=ContactInfo(name="Sean Johnston", email="sean@example.com", phone="+1 772 000 0000", location="Tavares, FL"),
        summary="Senior engineer who builds platforms.",
        skills=SkillCategories(languages=["Python"], backend=["FastAPI"]),
        experience=[
            ExperienceEntry(
                title="Senior Backend Engineer",
                company="Northwind",
                dates="01/2022 – Present",
                bullets=["Built APIs that cut latency by 30%."],
            )
        ],
        education=[
            EducationEntry(
                degree="Bachelor's Degree of Computer Science",
                institution="University of Central Florida",
                dates="Aug 2010 – May 2014",
            )
        ],
    )


def test_header_bar_template_keeps_bar_and_section_order(tmp_path: Path):
    pdf = tmp_path / "header.pdf"

    def draw(page: fitz.Page) -> None:
        page.draw_rect(fitz.Rect(0, 0, 595, 130), color=(0, 0, 0), fill=(0, 0, 0))
        page.insert_text((40, 48), "Adam Novak", fontsize=28, fontname="hebo", color=(1, 1, 1))
        page.insert_text((40, 78), "Senior Engineer", fontsize=14, fontname="helv", color=(1, 1, 1))
        page.insert_text((40, 108), "adam@example.com", fontsize=11, fontname="helv", color=(1, 1, 1))
        page.insert_text((400, 108), "Chorzow, Poland", fontsize=11, fontname="helv", color=(1, 1, 1))
        page.insert_text((40, 170), "Summary", fontsize=16, fontname="hebo", color=(0, 0, 0))
        page.insert_text((40, 196), "A long summary paragraph about building software for customers across several products and teams.", fontsize=11, fontname="helv", color=(0, 0, 0))
        page.insert_text((40, 240), "Skills", fontsize=16, fontname="hebo", color=(0, 0, 0))
        page.insert_text((40, 266), "Languages: Java, Python", fontsize=11, fontname="helv", color=(0, 0, 0))
        page.insert_text((40, 310), "Professional Experience", fontsize=16, fontname="hebo", color=(0, 0, 0))
        page.insert_text((40, 338), "Senior Engineer, Acme    01/2020 – Present", fontsize=13, fontname="hebo", color=(0, 0, 0))
        page.insert_text((40, 400), "Education", fontsize=16, fontname="hebo", color=(0, 0, 0))
        page.insert_text((40, 428), "Bachelor's degree Computer Science    09/2011 – 06/2015", fontsize=12, fontname="hebo", color=(0, 0, 0))

    _write(pdf, draw)
    style = analyze_template_pdf(pdf)
    assert style is not None
    assert style.header_bar_color == "#000000"
    assert style.sidebar_color is None
    assert style.section_order[:3] == ["summary", "skills", "experience"]
    assert style.job_pattern == "title_company_dates"
    html = render_template_style_html(style, _resume())
    assert "background: #000000" in html
    assert "Sean Johnston" in html
    assert "Senior Backend Engineer" in html
    assert "Northwind" in html
    assert html.index("Summary") < html.index("Skills") < html.index("Professional Experience")


def test_sidebar_template_puts_skills_in_the_bar(tmp_path: Path):
    pdf = tmp_path / "sidebar.pdf"

    def draw(page: fitz.Page) -> None:
        page.draw_rect(fitz.Rect(420, 0, 595, 842), color=(0.12, 0.23, 0.37), fill=(0.12, 0.23, 0.37))
        page.insert_text((28, 40), "Nemanja Stepic", fontsize=20, fontname="hebo", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 64), "Tech Lead", fontsize=13, fontname="helv", color=(0.12, 0.37, 0.82))
        page.insert_text((28, 92), "nemanja@example.com", fontsize=11, fontname="helv", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 112), "Belgrade, Serbia", fontsize=11, fontname="helv", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 150), "SUMMARY", fontsize=13, fontname="hebo", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 176), "Senior engineer with a decade of experience building SaaS products for distributed teams worldwide.", fontsize=11, fontname="helv", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 230), "PROFESSIONAL EXPERIENCE", fontsize=13, fontname="hebo", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 258), "Tech Lead    09/2023 – Present", fontsize=12, fontname="hebo", color=(0.07, 0.07, 0.07))
        page.insert_text((28, 276), "Netguru", fontsize=12, fontname="hebo", color=(0.12, 0.37, 0.82))
        page.insert_text((430, 50), "SKILLS", fontsize=13, fontname="hebo", color=(1, 1, 1))
        page.insert_text((430, 74), "Languages: Java, Python", fontsize=11, fontname="helv", color=(1, 1, 1))
        page.insert_text((430, 140), "EDUCATION", fontsize=13, fontname="hebo", color=(1, 1, 1))
        page.insert_text((430, 164), "Bachelor's Degree", fontsize=11, fontname="hebo", color=(1, 1, 1))

    _write(pdf, draw)
    style = analyze_template_pdf(pdf)
    assert style is not None
    assert style.sidebar_color is not None
    assert style.sidebar_side == "right"
    assert style.skills_in_sidebar is True
    assert style.education_in_sidebar is True
    assert style.job_pattern == "title_dates_company"
    assert style.header_bar_color is None
    assert style.skill_labels == ["Languages"]
    html = render_template_style_html(style, _resume())
    assert "<aside>" in html
    assert "position: fixed" in html
    aside = html.split("<aside>", 1)[1].split("</aside>", 1)[0]
    main = html.split("<main>", 1)[1].split("</main>", 1)[0]
    assert "Skills" in aside or "SKILLS" in aside
    assert "Education" in aside or "EDUCATION" in aside
    assert "Professional Experience" in main or "PROFESSIONAL EXPERIENCE" in main
    assert "Northwind" in main


def test_header_follows_sample_name_contact_and_bold_keywords():
    style = TemplateStyle(
        header_bar_color="#000000",
        name_color="#ffffff",
        name_align="left",
        heading_has_icon=True,
        job_pattern="title_company_dates",
        company_bold=False,
        section_order=["summary", "experience"],
    )
    resume = TailoredResumeContent(
        contact=ContactInfo(
            name="Sean Johnston Senior Software Engineer",
            email="sean@example.com",
            phone="+17723617147",
            location="+1 (415) Tavares, Florida, United States",
            linkedin="https://www.linkedin.com/in/sean",
        ),
        summary="Builds production systems with Python and FastAPI.",
        skills=SkillCategories(languages=["Python"], backend=["FastAPI"]),
        experience=[
            ExperienceEntry(
                title="Senior Software Engineer",
                company="Northwind",
                dates="01/2024 – Present",
                bullets=["Shipped FastAPI services for the analytics platform."],
            )
        ],
        education=[],
    )
    html = render_template_style_html(style, resume)
    assert "<h1>Sean Johnston</h1>" in html
    assert "Senior Software Engineer</p>" in html
    assert 'class="c-right"' in html
    assert "Tavares, Florida, United States" in html
    assert "+1 (415)" not in html
    assert html.index("sean@example.com") < html.index("Tavares, Florida")
    assert "<strong>Python</strong>" in html
    assert "<strong>FastAPI</strong>" in html
    assert "font-weight:400" in html
    assert "contact extra" in html


def test_measured_header_keeps_the_sample_slots_and_skill_labels():
    style = TemplateStyle(
        header_bar_color="#000000",
        header_bar_height=137.2,
        name_top=24.7,
        headline_top=65.0,
        contact_top=95.4,
        contact_size=12,
        margin_left=40,
        contact_fields=["email", "location"],
        contact_right_x=331,
        contact_layout="row",
        font_family="'Source Sans 3', Calibri, sans-serif",
        skill_labels=[
            "Languages",
            "Backend",
            "Frontend",
            "Databases",
            "AI Development",
            "Testing",
            "DevOps",
            "Engineering",
        ],
        company_bold=False,
    )
    resume = TailoredResumeContent(
        contact=ContactInfo(
            name="Sean Johnston",
            email="sean@example.com",
            phone="+17723617147",
            location="Tavares, Florida, United States",
            linkedin="https://www.linkedin.com/in/sean",
        ),
        summary="Builds production Python services.",
        skills=SkillCategories(
            languages=["Python"],
            backend=["FastAPI"],
            frontend=["React"],
            cloud=["Azure"],
            devops=["Docker"],
            databases=["PostgreSQL"],
            ai=["PyTorch"],
            tools=["Git", "Pytest"],
        ),
        experience=[
            ExperienceEntry(
                title="Senior Software Engineer",
                company="NextLink Labs",
                dates="11/2022 – 07/2026",
                bullets=["Shipped FastAPI services."],
            )
        ],
        education=[],
    )
    html = render_template_style_html(style, resume)
    assert "height: 145.2pt" in html
    assert "margin: -8pt" in html
    assert "left: 275.0pt" in html
    assert "margin: 28pt 0 28pt 0" in html
    assert "width: calc(100% + 40pt + 40pt)" in html
    assert "sean@example.com" in html
    assert "Tavares, Florida, United States" in html
    assert "+17723617147" not in html
    assert "linkedin.com" not in html
    assert "<strong>AI Development:</strong>" in html
    assert "<strong>Testing:</strong> Pytest" in html
    assert "<strong>DevOps:</strong> Docker, Azure" in html
    assert "<strong>Engineering:</strong> Git" in html
    assert "<strong>Cloud:</strong>" not in html
    assert "<strong>Tools:</strong>" not in html
    assert "<strong>AI:</strong>" not in html
    assert "font-weight:400" in html
    assert "Source Sans 3" in html


def test_sidebar_labels_keep_the_sample_names():
    style = TemplateStyle(
        sidebar_color="#1e3a5f",
        sidebar_side="right",
        sidebar_text_color="#ffffff",
        skills_in_sidebar=True,
        education_in_sidebar=True,
        skill_labels=[
            "Languages",
            "Backend",
            "Frontend",
            "Databases",
            "AI-Native Engineering",
            "Testing",
            "Cloud & DevOps",
            "Engineering",
        ],
        section_order=["summary", "skills", "experience", "education"],
        font_family='Roboto, "Segoe UI", sans-serif',
    )
    resume = TailoredResumeContent(
        contact=ContactInfo(name="Sean Johnston", email="sean@example.com", location="Tavares, Florida"),
        summary="Builds platforms.",
        skills=SkillCategories(
            languages=["Python"],
            backend=["FastAPI"],
            frontend=["React"],
            cloud=["Azure"],
            devops=["Docker"],
            databases=["PostgreSQL"],
            ai=["PyTorch"],
            tools=["Git", "Pytest"],
        ),
        experience=[
            ExperienceEntry(
                title="Senior Software Engineer",
                company="NextLink Labs",
                dates="11/2022 – 07/2026",
                bullets=["Shipped services."],
            )
        ],
        education=[EducationEntry(degree="Bachelor's", institution="UCF", dates="2010 – 2014")],
    )
    html = render_template_style_html(style, resume)
    aside = html.split("<aside>", 1)[1].split("</aside>", 1)[0]
    assert aside.count("SKILLS") + aside.count("Skills") == 1
    assert "<strong>AI-Native Engineering:</strong> PyTorch" in aside
    assert "<strong>Cloud &amp; DevOps:</strong> Azure, Docker" in aside or "<strong>Cloud & DevOps:</strong> Azure, Docker" in aside
    assert "<strong>Engineering:</strong> Git" in aside
    assert "<strong>Testing:</strong> Pytest" in aside
    assert "<strong>Cloud:</strong>" not in aside
    assert "<strong>DevOps:</strong>" not in aside
    assert "<strong>AI:</strong>" not in aside
    assert "<strong>Tools:</strong>" not in aside
    assert "position: fixed" in html
    assert html.count("<aside>") == 1


def test_centered_header_clusters_contact_on_the_sample_lines():
    style = TemplateStyle(
        name_color="#0e374e",
        name_align="center",
        name_size=25.5,
        name_top=23.7,
        headline_top=57.3,
        headline_italic=True,
        contact_top=88.4,
        contact_size=11.5,
        contact_fields=["email", "location"],
        contact_align="center",
        contact_spread=False,
        contact_item_gap=12.8,
        header_block_height=94.3,
        font_family="'Source Sans 3', sans-serif",
    )
    resume = TailoredResumeContent(
        contact=ContactInfo(name="Sean Johnston", email="sean@example.com", location="Tavares, Florida, United States"),
        summary="Builds platforms.",
        skills=SkillCategories(languages=["Python"]),
        experience=[ExperienceEntry(title="Senior Software Engineer", company="Northwind", dates="2020 – 2024", bullets=["Shipped."])],
        education=[],
    )
    html = render_template_style_html(style, resume)
    assert 'class="contact row center"' in html
    assert "column-gap:12.8pt" in html
    assert 'class="c-right"' not in html
    assert "height: 94.3pt" in html
    assert "top: 33.6pt" in html
    assert "top: 64.7pt" in html
    assert "margin: 23.7pt" in html
    assert "color: #0e374e" in html
