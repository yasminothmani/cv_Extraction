"""
CV Extraction API — FastAPI Backend
=====================================
Run with:  uvicorn app:app --reload
API runs at: http://localhost:8000

Bonus: open http://localhost:8000/docs for interactive Swagger UI
       open http://localhost:8000/redoc for ReDoc documentation

Endpoints:
  GET  /           → welcome message
  GET  /health     → server status check
  POST /extract    → upload CV file, get extracted JSON back
"""

from fastapi import FastAPI, File, UploadFile, HTTPException 
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List
from pathlib import Path
from dotenv import load_dotenv
import pdfplumber
import docx2txt
import requests as http_requests
import shutil
import json
import re
import os
import base64

# Load .env file — must be in the same folder as app.py
load_dotenv(Path(__file__).parent / ".env")


# ──────────────────────────────────────────────────────────────────────────────
# APP SETUP
# ──────────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="CV Extraction API",
    description="""
how to build a CV extraction pipeline as a REST API.

Upload a PDF or DOCX CV → get back structured JSON → use it to auto-fill a form.

**Try it hereeee**: use the `/extract` endpoint below, click "Try it out", upload a CV.
    """,
    version="1.0.0",
)

# CORS — allows the frontend (opened from a file or different port) to call this API
# Without this, the browser blocks the request with a CORS error
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],       
    allow_methods=["*"],
    allow_headers=["*"],
)

UPLOAD_FOLDER = Path(__file__).parent.parent / "uploads"
UPLOAD_FOLDER.mkdir(exist_ok=True)


# ──────────────────────────────────────────────────────────────────────────────
# PYDANTIC MODELS
# (FastAPI uses these to document and validate the response shape)
# ──────────────────────────────────────────────────────────────────────────────

class ContactInfo(BaseModel):
    email:    Optional[str] = None
    phone:    Optional[str] = None
    linkedin: Optional[str] = None
    github:   Optional[str] = None
    location: Optional[str] = None

class ExperienceEntry(BaseModel):
    title:       Optional[str] = None
    company:     Optional[str] = None
    start_date:  Optional[str] = None
    end_date:    Optional[str] = None
    description: Optional[str] = None

class EducationEntry(BaseModel):
    degree:      Optional[str] = None
    field:       Optional[str] = None
    institution: Optional[str] = None
    start_date:  Optional[str] = None
    end_date:    Optional[str] = None

class LanguageEntry(BaseModel):
    language: str
    level:    Optional[str] = None

class CVResult(BaseModel):
    name:                Optional[str]            = None
    contact:             ContactInfo               = ContactInfo()
    summary:             Optional[str]            = None
    skills:              List[str]                 = []
    experience:          List[ExperienceEntry]     = []
    education:           List[EducationEntry]      = []
    spoken_languages:    List[LanguageEntry]       = []
    certifications:      List[str]                 = []
    seniority_level:     Optional[str]            = None
    years_of_experience: Optional[float]          = None


# ──────────────────────────────────────────────────────────────────────────────
# TEXT EXTRACTION
# ──────────────────────────────────────────────────────────────────────────────

def extract_text(filepath: str) -> str:   #How text is extracted from PDF/DOCX/TXT
    """
    Pull plain text from PDF (pdfplumber → pypdf fallback), DOCX, or TXT.
    For PDFs: also extracts hyperlinks from page annotations — this catches
    LinkedIn and GitHub URLs that are hidden behind clickable text rather
    than written out as plain text (very common in designed CVs).
    """
    from pypdf import PdfReader
    ext  = Path(filepath).suffix.lower()
    text = ""

    if ext == ".pdf":
        # Primary: pdfplumber (layout-aware) + annotation hyperlinks
        hyperlinks = []
        try:
            with pdfplumber.open(filepath) as pdf:
                for page in pdf.pages:
                    # Extract visible text
                    t = page.extract_text()
                    if t:
                        text += t + "\n\n"
                    # Extract hyperlinks from PDF annotations
                    # This catches LinkedIn/GitHub URLs hidden behind "click here" text
                    try:
                        if page.annots:
                            for annot in page.annots:
                                uri = annot.get("uri") or annot.get("URI") or ""
                                if uri and uri.startswith("http"):
                                    hyperlinks.append(uri)
                    except Exception:
                        pass   # some PDFs have malformed annotations — safe to skip

        except Exception as e:
            print(f"[pdfplumber error] {e}")

        # Fallback: pypdf (also tries to extract hyperlinks)
        if not text.strip():
            print("[PDF] pdfplumber empty — trying pypdf fallback")
            try:
                reader = PdfReader(filepath)
                for page in reader.pages:
                    text += (page.extract_text() or "") + "\n\n"
                    # pypdf annotation extraction
                    try:
                        if "/Annots" in page:
                            for annot in page["/Annots"]:
                                obj = annot.get_object()
                                uri = obj.get("/A", {}).get("/URI", "")
                                if uri and uri.startswith("http"):
                                    hyperlinks.append(uri)
                    except Exception:
                        pass
            except Exception as e:
                print(f"[pypdf error] {e}")

        # Append hyperlinks as a dedicated section at the end of the text
        # The LLM reads this section and picks up LinkedIn/GitHub URLs from it
        if hyperlinks:
            unique_links = list(dict.fromkeys(hyperlinks))  # deduplicate, preserve order
            text += "\n\nHYPERLINKS FOUND IN CV:\n" + "\n".join(unique_links)
            print(f"   [PDF] Found {len(unique_links)} hyperlink(s) in annotations")

    elif ext == ".docx":
        text = docx2txt.process(filepath)

    elif ext in (".txt", ".md"):
        with open(filepath, encoding="utf-8", errors="ignore") as f:
            text = f.read()

    return text.strip()


# ──────────────────────────────────────────────────────────────────────────────
# SECTION SEGMENTATION
# ──────────────────────────────────────────────────────────────────────────────

SECTION_PATTERNS = {
    "summary": (
        r"^(summary|profile|about\s*me|professional\s+summary|objective|career\s+objective|personal\s+statement"
        r"|profil|à\s*propos|présentation|introduction|objet|objectif\s+professionnel)"
    ),
    "experience": (
        r"^(experience|work\s+experience|employment|career|work\s+history|professional\s+experience|positions?\s+held"
        r"|expériences?\s+pro|expériences?\s+professionnelles?|parcours\s+professionnel"
        r"|emplois?|postes?\s+occupés?|activités?\s+professionnelles?)"
    ),
    "education": (
        r"^(education|academic|qualifications?|degrees?|studies|schooling|university"
        r"|formation|formations?\s+académiques?|diplômes?|études?|parcours\s+académique"
        r"|cursus|scolarité|enseignement)"
    ),
    "skills": (
        r"^(skills?|technical\s+skills?|core\s+competencies|competencies|expertise|technologies|tech\s+stack"
        r"|compétences?|compétences?\s+techniques?|savoir.faire|outils?|technologies?\s+maîtrisées?)"
    ),
    "certifications": (
        r"^(certif|licenses?|accreditation|credentials?|courses?|training"
        r"|certifications?|formations?|licences?|habilitations?|attestations?)"
    ),
    "languages": (
        r"^(languages?|spoken\s+languages?|linguistic"
        r"|langues?|langues?\s+parlées?|compétences?\s+linguistiques?)"
    ),
    "projects": (
        r"^(projects?|portfolio|open.?source|personal\s+projects?|side\s+projects?"
        r"|projets?|réalisations?|projets?\s+personnels?|travaux?)"
    ),
    "awards": (
        r"^(awards?|honors?|achievements?|recognition|scholarships?"
        r"|prix|distinctions?|récompenses?|bourses?|mentions?\s+honorables?)"
    ),
}

def segment(text: str) -> dict:
    """Split CV text into named sections using header regex matching."""
    sects   = {k: [] for k in SECTION_PATTERNS}
    sects["header"] = []
    current = "header"
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            sects[current].append("")
            continue
        matched = False
        if len(s) < 55:
            for name, pat in SECTION_PATTERNS.items():
                if re.match(pat, s, re.IGNORECASE):
                    current = name
                    matched = True
                    break
        if not matched:
            sects[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sects.items()}


# ──────────────────────────────────────────────────────────────────────────────
# CONTACT & PERSONAL INFO
# ──────────────────────────────────────────────────────────────────────────────

def extract_emails(text: str) -> list:
    return list(set(re.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", text)))

def extract_phones(text: str) -> list:
    pattern = r"(?:\+?\d{1,3}[\s.\-]?)?(?:\(?\d{2,4}\)?[\s.\-]?){2,4}\d{2,4}"
    phones  = re.findall(pattern, text)
    return list(set(p.strip() for p in phones if len(re.sub(r"\D", "", p)) >= 7))

def extract_linkedin(text: str) -> Optional[str]:
    m = re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/([\w\-]+)", text, re.IGNORECASE)
    return f"https://linkedin.com/in/{m.group(1)}" if m else None

def extract_github(text: str) -> Optional[str]:
    m = re.search(r"(?:https?://)?(?:www\.)?github\.com/([\w\-]+)", text, re.IGNORECASE)
    return f"https://github.com/{m.group(1)}" if m else None

def extract_location(header_text: str) -> Optional[str]:
    m = re.search(r"([A-Z][a-zA-Z\s]+)[,\-\u2013|]+\s*([A-Z][a-zA-Z\s]{2,30})", header_text)
    return m.group(0).strip() if m else None

def extract_name(text: str) -> Optional[str]:
    """
    3-strategy name detection:
      1. First 2-5 word line where all words start with capital letter
      2. Line immediately before the first email address
    """
    lines = [l.strip() for l in text.split("\n") if l.strip()]

    # Strategy 1: capitalized multi-word line in top 8 lines
    for line in lines[:8]:
        words = line.split()
        if 2 <= len(words) <= 5:
            if all(w[0].isupper() for w in words if w.isalpha() and len(w) > 1):
                if not re.match(r"curriculum|resume|cv|contact|profile|university|bachelor|master", line, re.IGNORECASE):
                    return line

    # Strategy 2: line before the first email
    emails = extract_emails(text)
    if emails:
        idx    = text.find(emails[0])
        before = [l.strip() for l in text[:idx].split("\n") if l.strip()]
        if before:
            return before[-1]

    return None


# ──────────────────────────────────────────────────────────────────────────────
# SKILLS — full ontology matching (same as notebook)
# ──────────────────────────────────────────────────────────────────────────────

SKILL_ONTOLOGY = {
    "languages": [
        "Python", "Java", "JavaScript", "TypeScript", "C\\+\\+", "C#", "C",
        "Go", "Golang", "Rust", "Ruby", "PHP", "Swift", "Kotlin", "Scala",
        "R", "MATLAB", "Perl", "Bash", "Shell", "PowerShell", "Lua",
        "Dart", "Elixir", "Haskell", "Julia", "VBA", "SAS",
    ],
    "web_frontend": [
        "HTML", "CSS", "SASS", "SCSS", "Bootstrap", "Tailwind",
        "React", "Vue", "Angular", "Svelte", "Next\\.js", "Nuxt",
        "Redux", "Webpack", "Vite", "GraphQL", "REST", "jQuery",
    ],
    "web_backend": [
        "Node\\.js", "Express", "Django", "Flask", "FastAPI", "Spring",
        "Laravel", "Rails", "ASP\\.NET", "NestJS", "Microservices", "Serverless",
    ],
    "databases": [
        "SQL", "PostgreSQL", "MySQL", "SQLite", "MariaDB", "Oracle",
        "MongoDB", "Redis", "Cassandra", "DynamoDB", "Elasticsearch",
        "Firebase", "Snowflake", "BigQuery", "Redshift", "Hive",
    ],
    "cloud_devops": [
        "AWS", "Azure", "GCP", "Google Cloud", "DigitalOcean", "Heroku",
        "Docker", "Kubernetes", "Terraform", "Ansible",
        "CI/CD", "Jenkins", "GitHub Actions", "GitLab CI",
        "Linux", "Unix", "Git", "GitHub", "GitLab",
        "Prometheus", "Grafana", "Datadog",
    ],
    "data_ml": [
        "Machine Learning", "Deep Learning", "NLP", "Computer Vision",
        "TensorFlow", "PyTorch", "Keras", "scikit-learn", "XGBoost",
        "LightGBM", "Pandas", "NumPy", "SciPy", "Matplotlib", "Seaborn",
        "Plotly", "Jupyter", "Apache Spark", "Kafka", "Airflow",
        "MLflow", "Hugging Face", "OpenCV", "NLTK", "spaCy",
        "Tableau", "Power BI", "Looker", "dbt", "ETL",
    ],
    "mobile": [
        "iOS", "Android", "React Native", "Flutter", "Xamarin", "SwiftUI",
    ],
    "security": [
        "Cybersecurity", "Penetration Testing", "OWASP", "OAuth",
        "JWT", "Cryptography", "GDPR", "ISO 27001",
    ],
    "methodology": [
        "Agile", "Scrum", "Kanban", "DevOps", "TDD", "BDD",
        "SOLID", "Design Patterns", "Clean Code",
    ],
    "tools": [
        "Jira", "Confluence", "Trello", "Notion", "Slack", "VS Code",
        "IntelliJ", "Eclipse", "Postman", "Figma", "Adobe XD",
        "Microsoft Office", "Excel", "PowerPoint",
    ],
    "soft_skills": [
        "Leadership", "Communication", "Problem Solving", "Teamwork",
        "Project Management", "Time Management", "Critical Thinking",
        "Creativity", "Adaptability", "Mentoring",
    ],
}

def extract_skills(text: str) -> list:
    """Match skills using word-boundary regex across the full ontology."""
    found = []
    for category, skill_list in SKILL_ONTOLOGY.items():
        for skill in skill_list:
            pattern = r"(?<![\w\-])" + skill + r"(?![\w\-])"
            if re.search(pattern, text, re.IGNORECASE):
                clean = skill.replace("\\+\\+", "++").replace("\\.", ".").replace("\\-", "-")
                found.append(clean)
    return sorted(set(found))


# ──────────────────────────────────────────────────────────────────────────────
# WORK EXPERIENCE
# ──────────────────────────────────────────────────────────────────────────────

_DATE_PAT = (
    # English months (full + abbreviated)
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
    r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"[\s,\']*(?:\d{2,4})"
    # French months (full + abbreviated, with accents)
    r"|(?:janv?(?:ier)?|févr?(?:ier)?|mars|avr(?:il)?|mai|juin"
    r"|juil(?:let)?|ao(?:û|u)t|sept?(?:embre)?|oct(?:obre)?|nov(?:embre)?|déc(?:embre)?)"
    r"[\s,\']*(?:\d{2,4})"
    # Numeric + year-only formats
    r"|\d{1,2}/\d{4}|\d{4}/\d{1,2}|Q[1-4]\s*\d{4}|\d{4}"
)
DATE_RANGE_RE = re.compile(
    rf"({_DATE_PAT})"
    r"\s*(?:[-\u2013\u2014to\u00e0–—/]+|jusqu[\'\']à|jusqu[\'\']au|au)\s*"
    rf"({_DATE_PAT}|Present|Current|Now|Ongoing|Till date"
    r"|[Aa]ujourd\'hui|[Ee]n cours|[Aa]ctuel(?:lement)?|[Aa] ce jour|[Cc]e jour)",
    re.IGNORECASE,
)

TITLE_WORDS = [
    # English
    "Engineer", "Developer", "Manager", "Director", "Lead", "Head",
    "Analyst", "Consultant", "Designer", "Architect", "Specialist",
    "Coordinator", "Officer", "Executive", "Intern", "Associate",
    "Principal", "Senior", "Junior", "VP", "President", "Founder",
    "CTO", "CEO", "Researcher", "Scientist", "Professor", "Instructor",
    # French
    "Ingénieur", "Développeur", "Développeuse", "Responsable", "Directeur",
    "Directrice", "Chef", "Analyste", "Consultant", "Consultante",
    "Concepteur", "Architecte", "Spécialiste", "Stagiaire", "Alternant",
    "Alternante", "Chargé", "Chargée", "Technicien", "Technicienne",
    "Assistant", "Assistante", "Professeur",
]

def extract_experience(exp_text: str) -> List[ExperienceEntry]:
    """Parse work experience using date ranges as anchors."""
    if not exp_text.strip():
        return []

    jobs    = []
    matches = list(DATE_RANGE_RE.finditer(exp_text))
    if not matches:
        return []

    for i, m in enumerate(matches):
        prev   = matches[i-1].end() if i > 0 else 0
        before = exp_text[prev:m.start()].strip()
        nxt    = matches[i+1].start() if i+1 < len(matches) else len(exp_text)
        desc   = exp_text[m.end():nxt].strip()[:500]

        lines = [l.strip() for l in before.split("\n") if l.strip()]
        title = company = None

        for line in reversed(lines[-3:]):
            if any(w.lower() in line.lower() for w in TITLE_WORDS):
                title = line
            elif re.match(r"[A-Z]", line) and not title:
                company = line

        if not title and lines:
            title = lines[-1]
        if not company and len(lines) > 1:
            company = lines[-2]

        jobs.append(ExperienceEntry(
            title       = title,
            company     = company,
            start_date  = m.group(1).strip() if m.group(1) else None,
            end_date    = m.group(2).strip() if m.group(2) else None,
            description = desc or None,
        ))
    return jobs


# ──────────────────────────────────────────────────────────────────────────────
# EDUCATION
# ──────────────────────────────────────────────────────────────────────────────

DEGREE_PATTERNS = [
    r"Ph\.?D|Doctor(?:ate)?",
    r"M\.?Sc?\.?|Master(?:s)?(?:\s+of\s+Science)?(?:\s+in)?",
    r"M\.?B\.?A\.?|Master\s+of\s+Business",
    r"B\.?Sc?\.?|Bachelor(?:s)?(?:\s+of\s+Science)?(?:\s+in)?",
    r"B\.?A\.?|Bachelor\s+of\s+Arts",
    r"B\.?Eng\.?|Bachelor\s+of\s+Engineering",
    r"Associate",
    r"High\s+School|Secondary|Baccalaureate|Bac\b|Diplom",
]

def extract_education(edu_text: str) -> List[EducationEntry]:
    """Detect degree entries using degree keyword anchors."""
    if not edu_text.strip():
        return []

    entries = []
    lines   = [l.strip() for l in edu_text.split("\n") if l.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        degree_match = None
        for pat in DEGREE_PATTERNS:
            m = re.search(pat, line, re.IGNORECASE)
            if m:
                degree_match = m.group(0)
                break

        if degree_match:
            ctx   = " ".join(lines[i:i+5])
            dates = DATE_RANGE_RE.findall(ctx)
            start, end = (dates[0][0].strip(), dates[0][1].strip()) if dates else (None, None)

            field_m = re.search(
                rf"{re.escape(degree_match)}\s+(?:in|of|:)?\s*([A-Z][\w\s&]+)",
                line, re.IGNORECASE
            )
            field = field_m.group(1).strip() if field_m else None

            # Look for institution name in surrounding lines
            inst = next(
                (l for l in lines[i+1:i+5]
                 if re.search(r"university|college|school|institute|academy|polytechnic|sup\b|esprit|iset|enit|insat", l, re.IGNORECASE)),
                lines[i+1] if i+1 < len(lines) else None
            )

            entries.append(EducationEntry(
                degree      = degree_match,
                field       = field,
                institution = inst,
                start_date  = start,
                end_date    = end,
            ))
            i += 4
        else:
            i += 1
    return entries


# ──────────────────────────────────────────────────────────────────────────────
# LANGUAGES
# ──────────────────────────────────────────────────────────────────────────────

LANGUAGE_NAMES = [
    "English", "French", "Arabic", "Spanish", "German", "Italian",
    "Portuguese", "Russian", "Chinese", "Mandarin", "Japanese", "Korean",
    "Dutch", "Turkish", "Hindi", "Bengali", "Swedish", "Polish",
    "Ukrainian", "Romanian", "Greek", "Hebrew", "Danish", "Finnish",
]
PROFICIENCY = r"(native|fluent|bilingual|proficient|advanced|upper.intermediate|intermediate|basic|beginner|elementary|A1|A2|B1|B2|C1|C2)"

def extract_languages(text: str, lang_section: str = "") -> List[LanguageEntry]:
    """Detect spoken languages + proficiency level."""
    combined = lang_section + "\n" + text[:600]
    results  = []
    for lang in LANGUAGE_NAMES:
        m = re.search(rf"\b{lang}\b\s*[:\-\u2013(]?\s*{PROFICIENCY}?", combined, re.IGNORECASE)
        if m:
            level_m = re.search(PROFICIENCY, m.group(0), re.IGNORECASE)
            results.append(LanguageEntry(
                language = lang,
                level    = level_m.group(1).capitalize() if level_m else "Mentioned",
            ))
    return results


# ──────────────────────────────────────────────────────────────────────────────
# CERTIFICATIONS
# ──────────────────────────────────────────────────────────────────────────────

def extract_certifications(cert_text: str) -> list:
    """Parse certifications section into a list of strings."""
    if not cert_text.strip():
        return []
    certs = []
    for line in cert_text.split("\n"):
        line = line.strip().lstrip("•-*").strip()
        if len(line) < 4:
            continue
        year_m = re.search(r"(20\d{2}|19\d{2})", line)
        year   = year_m.group(0) if year_m else None
        name   = re.sub(r"[-\u2013|]?\s*(?:20|19)\d{2}.*$", "", line).strip()
        if name:
            certs.append(f"{name} ({year})" if year else name)
    return certs


# ──────────────────────────────────────────────────────────────────────────────
# SENIORITY & YEARS OF EXPERIENCE
# ──────────────────────────────────────────────────────────────────────────────

def estimate_years(experience_list: List[ExperienceEntry], raw_text: str) -> Optional[float]:
    """Calculate total years from date ranges. Falls back to earliest year found."""
    from datetime import datetime
    try:
        from dateparser import parse as dp
        total_months = 0
        for job in experience_list:
            if not job.start_date:
                continue
            start = dp(job.start_date)
            end_str = job.end_date or "Present"
            end = dp(end_str) if end_str.lower() not in ("present", "current", "now", "ongoing") else datetime.now()
            if start and end and end > start:
                total_months += (end.year - start.year) * 12 + (end.month - start.month)
        if total_months > 0:
            return round(total_months / 12, 1)
    except ImportError:
        pass
    # Fallback: use earliest year in text
    years = re.findall(r"\b(20[012]\d|19[89]\d)\b", raw_text)
    if len(years) >= 2:
        from datetime import datetime
        sorted_years = sorted(set(int(y) for y in years))
        return float(datetime.now().year - sorted_years[0])
    return None

def estimate_seniority(years: Optional[float], experience_list: List[ExperienceEntry]) -> Optional[str]:
    title_text = " ".join(j.title or "" for j in experience_list).lower()
    if any(t in title_text for t in ["director", "vp ", "vice president", "head of", "chief", "cto", "ceo"]):
        return "Executive"
    if any(t in title_text for t in ["principal", "staff", "lead ", "architect"]):
        return "Lead"
    if (years and years >= 8) or "senior" in title_text:
        return "Senior"
    if (years and years >= 3) or "mid" in title_text:
        return "Mid"
    if (years and years >= 1) or "junior" in title_text or "intern" in title_text:
        return "Junior"
    return "Entry"


# ──────────────────────────────────────────────────────────────────────────────
# MAIN PIPELINE
# ──────────────────────────────────────────────────────────────────────────────

def run_pipeline(filepath: str) -> CVResult:
    """
    Full extraction pipeline — same logic as the Colab notebook.
    Takes a file path, returns a CVResult object.
    """
    text   = extract_text(filepath)
    sects  = segment(text)
    emails = extract_emails(text)
    phones = extract_phones(text)

    # Use the header section for location/name (top of CV before any section header)
    header_text = sects.get("header", text[:500])

    experience = extract_experience(sects.get("experience", ""))
    years      = estimate_years(experience, text)

    return CVResult(
        name    = extract_name(text),
        contact = ContactInfo(
            email    = emails[0] if emails else None,
            phone    = phones[0] if phones else None,
            linkedin = extract_linkedin(text),
            github   = extract_github(text),
            location = extract_location(header_text),
        ),
        summary             = sects.get("summary") or None,
        skills              = extract_skills(text),
        experience          = experience,
        education           = extract_education(sects.get("education", "")),
        spoken_languages    = extract_languages(text, sects.get("languages", "")),
        certifications      = extract_certifications(sects.get("certifications", "")),
        years_of_experience = years,
        seniority_level     = estimate_seniority(years, experience),
    )


# ──────────────────────────────────────────────────────────────────────────────
# LLM CHECKER  (OpenRouter — reads the ORIGINAL FILE, fixes & completes missing fields)
# ──────────────────────────────────────────────────────────────────────────────

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OR_MODEL           = os.environ.get("OR_MODEL", "google/gemini-2.0-flash-001")
OR_URL             = "https://openrouter.ai/api/v1/chat/completions"


def find_missing_fields(result: dict) -> dict:
    """
    Inspect the regex result dict and collect fields that are None / empty.
    experience is ALWAYS included — regex often misses it completely.
    """
    missing = {}

    for key in ["name", "summary", "years_of_experience", "seniority_level"]:
        if not result.get(key):
            missing[key] = None

    contact = result.get("contact", {})
    missing_contact = {
        k: None for k in ["email", "phone", "location", "linkedin", "github"]
        if not contact.get(k)
    }
    if missing_contact:
        missing["contact"] = missing_contact

    for key in ["education", "certifications", "spoken_languages"]:
        if not result.get(key):
            missing[key] = []

    if not result.get("skills"):
        missing["skills"] = []

    # Always send experience so LLM can fix/complete it
    missing["experience"] = result.get("experience", [])

    return missing


# ← no cv_text param here — the LLM sees the CV as images directly
def build_checker_prompt(missing_fields: dict) -> str:
    """
    Build the prompt telling the LLM what to fix.
    No CV text included — the LLM receives the CV as page images.
    """
    fields_desc = json.dumps(missing_fields, indent=2, default=str)
    return f"""
You are an expert CV data extraction assistant.

The images attached are the pages of the original CV.
You can see the real layout, columns, tables, and design exactly as the candidate made it.

A regex pipeline already ran on this CV but the fields below are missing or incomplete.
Fill ONLY these fields by reading the CV images:

{fields_desc}

STRICT RULES:

1. experience — MOST IMPORTANT. Extract every single job entry:
   - title: the job title (e.g. "Data Analyst", "Software Engineer Intern")
   - company: organization name — look near the title, separated by | @ · "at" "chez"
   - start_date / end_date: any date format — "Jan 2022", "01/2022", "2022",
     "Juin 2023", "janvier 2022". Use "Present" for current positions.
   - description: bullet points below the title (max 300 chars)
   Even if dates or company are missing, still include the entry — do NOT skip.

2. education — Extract every degree:
   - degree: "Master", "Bachelor", "Licence", "Ingénieur", "DUT", "BTS"
   - field: e.g. "Computer Science", "Data Science"
   - institution: university or school name
   - start_date / end_date: years of attendance

3. linkedin: full URL — https://linkedin.com/in/username
4. github:   full URL — https://github.com/username

5. Return ONLY raw JSON — no markdown, no code fences, no explanation.
   Use null or [] for fields truly absent from the CV.

6. JSON structure:
   experience: [{{"title":"","company":"","start_date":"","end_date":"","description":""}}]
   education:  [{{"degree":"","field":"","institution":"","start_date":"","end_date":""}}]
   spoken_languages: [{{"language":"","level":""}}]
   skills: ["skill1","skill2"]
   seniority_level: Junior | Mid | Senior | Lead | Executive
"""


def pdf_to_images_b64(filepath: str, max_pages: int = 4) -> list:
    """
    Convert PDF pages to base64 JPEG images.
    Returns list of base64 strings — one per page (up to max_pages).
    Falls back to empty list if pdf2image / poppler not installed.
    """
    try:
        from pdf2image import convert_from_path
        pages = convert_from_path(filepath, dpi=150, first_page=1, last_page=max_pages)
        images = []
        for page in pages:
            import io
            buf = io.BytesIO()
            page.save(buf, format="JPEG", quality=85)
            images.append(base64.b64encode(buf.getvalue()).decode("utf-8"))
        print(f"   [Vision] Converted {len(images)} page(s) to images")
        return images
    except Exception as e:
        print(f"   [Vision] pdf2image not available: {e}")
        return []


def call_openrouter(prompt: str, filepath: str, fallback_text: str = "") -> dict:
    """
    Call the LLM checker. Three-tier strategy:

    Tier 1 — Vision (best): convert PDF pages to images → LLM sees real layout
             Works on any design, any language, any column layout. Free on OpenRouter.

    Tier 2 — File attachment: send raw file as base64 (requires $0.50 balance)
             Skipped automatically if pdf2image not installed.

    Tier 3 — Text fallback: send extracted text in the prompt
             Always works, slightly less accurate on complex layouts.
    """
    if not OPENROUTER_API_KEY:
        print("[LLM] No OPENROUTER_API_KEY set — skipping")
        return {}

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type":  "application/json",
    }

    # ── Tier 1: Vision mode — PDF pages as images ────────────────────────────
    ext = Path(filepath).suffix.lower()
    if ext == ".pdf":
        images = pdf_to_images_b64(filepath)
        if images:
            print(f"   [LLM] Vision mode — sending {len(images)} page image(s)")
            # Build content: all page images + the prompt text
            user_content = [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img}"}}
                for img in images
            ]
            user_content.append({"type": "text", "text": prompt})

            body = {
                "model": OR_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a precise CV parser. Return only raw valid JSON. "
                            "No markdown, no code fences, no explanation. "
                            "You receive the CV pages as images — read them visually. "
                            "You handle any layout: columns, tables, designed CVs, "
                            "any language (English, French, Arabic…)."
                        ),
                    },
                    {"role": "user", "content": user_content},
                ],
                "max_tokens":  2500,
                "temperature": 0.0,
            }
            try:
                resp = http_requests.post(OR_URL, headers=headers, json=body, timeout=90)
                if resp.ok:
                    raw = resp.json()["choices"][0]["message"]["content"].strip()
                    raw = re.sub(r"^```json\s*|^```\s*|```$", "", raw, flags=re.MULTILINE).strip()
                    print("   [LLM] Vision mode succeeded ✅")
                    return json.loads(raw)
                else:
                    print(f"   [LLM] Vision failed ({resp.status_code}) — trying text fallback")
            except Exception as e:
                print(f"   [LLM] Vision error: {e} — trying text fallback")

    # ── Tier 2: File attachment (PDF $0.50 balance required) ─────────────────
    # Only tried for DOCX since vision doesn't apply to Word files
    if ext in (".docx", ".doc"):
        mime_map = {
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".doc":  "application/msword",
        }
        mime_type = mime_map[ext]
        with open(filepath, "rb") as f:
            file_b64 = base64.b64encode(f.read()).decode("utf-8")

        print(f"   [LLM] File attachment mode ({ext})")
        body = {
            "model": OR_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a precise CV parser. Return only raw valid JSON. "
                        "No markdown, no code fences, no explanation."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": Path(filepath).name,
                                "file_data": f"data:{mime_type};base64,{file_b64}",
                            }
                        },
                        {"type": "text", "text": prompt}
                    ],
                },
            ],
            "max_tokens":  2500,
            "temperature": 0.0,
        }
        try:
            resp = http_requests.post(OR_URL, headers=headers, json=body, timeout=60)
            if resp.ok:
                raw = resp.json()["choices"][0]["message"]["content"].strip()
                raw = re.sub(r"^```json\s*|^```\s*|```$", "", raw, flags=re.MULTILINE).strip()
                print("   [LLM] File attachment mode succeeded ✅")
                return json.loads(raw)
            else:
                print(f"   [LLM] File attachment failed ({resp.status_code}) — falling back to text")
        except Exception as e:
            print(f"   [LLM] File attachment error: {e} — falling back to text")

    # ── Tier 3: Text fallback — always works ─────────────────────────────────
    return _call_openrouter_text(prompt, fallback_text, headers)


def _call_openrouter_text(prompt: str, cv_text: str, headers: dict) -> dict:
    """
    Text-only fallback. Appends extracted CV text directly in the prompt.
    Used when vision and file attachment are both unavailable.
    """
    full_prompt = prompt + f"\n\nCV TEXT (extracted):\n{cv_text[:6000]}"
    body = {
        "model": OR_MODEL,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a precise CV parser. Return only raw valid JSON. "
                    "No markdown, no code fences, no explanation. "
                    "You excel at extracting work experience, education entries, "
                    "company names, date ranges, LinkedIn and GitHub URLs "
                    "even from unusual or non-English CV formats."
                ),
            },
            {"role": "user", "content": full_prompt},
        ],
        "max_tokens":  2500,
        "temperature": 0.0,
    }
    try:
        resp = http_requests.post(OR_URL, headers=headers, json=body, timeout=60)
        if not resp.ok:
            print(f"   [LLM] Text fallback error {resp.status_code}: {resp.text[:200]}")
            return {}
        raw = resp.json()["choices"][0]["message"]["content"].strip()
        raw = re.sub(r"^```json\s*|^```\s*|```$", "", raw, flags=re.MULTILINE).strip()
        print("   [LLM] Text fallback mode succeeded ✅")
        return json.loads(raw)
    except Exception as e:
        print(f"   [LLM] text fallback error: {e}")
        return {}


def merge_llm_fixes(result: dict, llm_fixes: dict) -> dict:
    """
    Merge LLM fixes back into the regex result.
    Regex values take priority — LLM only fills what is missing.
    Exception: experience is replaced by LLM if it found more/better entries.
    """
    merged = result.copy()

    for key, value in llm_fixes.items():

        if key == "contact" and isinstance(value, dict):
            for sub_key, sub_val in value.items():
                if sub_val and not merged.get("contact", {}).get(sub_key):
                    merged.setdefault("contact", {})[sub_key] = sub_val
                    print(f"   ✅ Fixed contact.{sub_key} → {sub_val}")

        elif key == "experience" and isinstance(value, list):
            existing = merged.get("experience", [])
            if len(value) >= len(existing):
                merged["experience"] = value
                print(f"   ✅ experience → {len(value)} entries (LLM)")
            else:
                # Patch individual missing fields entry by entry
                for i, job in enumerate(existing):
                    if i < len(value):
                        for field in ["company", "start_date", "end_date", "description"]:
                            if not job.get(field) and value[i].get(field):
                                job[field] = value[i][field]
                                print(f"   ✅ Patched experience[{i}].{field}")
                merged["experience"] = existing

        elif key == "skills" and isinstance(value, list):
            if value and not merged.get("skills"):
                merged["skills"] = value
                print(f"   ✅ Fixed skills → {len(value)} items")

        elif isinstance(value, list):
            if value and not merged.get(key):
                merged[key] = value
                print(f"   ✅ Fixed {key} → {len(value)} entries")

        else:
            if value and not merged.get(key):
                merged[key] = value
                print(f"   ✅ Fixed {key} → {str(value)[:60]}")

    return merged


# ──────────────────────────────────────────────────────────────────────────────
# ROUTES
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/", tags=["Info"])
def root():
    return {
        "message": "CV Extraction API is running 🚀",
        "docs":    "http://localhost:8000/docs",
        "extract": "POST http://localhost:8000/extract",
    }


@app.get("/health", tags=["Info"])
def health():
    """Quick check that the server is alive."""
    return {
        "status":  "ok",
        "message": "Server is running",
        "llm":     "enabled" if OPENROUTER_API_KEY else "disabled (no OPENROUTER_API_KEY in .env)",
        "model":   OR_MODEL,
    }

#The main backend route: where FastAPI receives the file

#create a POST endpoint /extract
@app.post(
    "/extract",
    response_model=CVResult,
    tags=["Extraction"],
    summary="Upload a CV and extract structured data",
    description="""
Upload a PDF, DOCX, or TXT CV file.

Pipeline:
1. Regex + NLP extraction (fast, local) — works on extracted text
2. LLM checker via OpenRouter — reads the ORIGINAL FILE directly, fixes missing fields
3. Returns merged best-of-both JSON

**Configure** your OpenRouter key in `backend/.env`.
    """,
)

async def extract(
    #This matches the frontend line: formData.append('file', file)
    file: UploadFile = File(..., description="CV file — PDF, DOCX, or TXT")
):
    allowed = {".pdf", ".docx", ".txt", ".md"}
    ext     = Path(file.filename).suffix.lower()
    if ext not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(allowed)}"
        )

    #Where FastAPI saves the uploaded file temporarily
    save_path = UPLOAD_FOLDER / file.filename
    with open(save_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    try:
        # Step 1 — regex pipeline runs on extracted text
        print(f"\n📄 Processing: {file.filename}")
        regex_result = run_pipeline(str(save_path))          #That line launches the local extraction pipeline
        print(f"   Regex done: {regex_result.name or 'unknown'}")

        # Step 2 — LLM checker reads the ORIGINAL FILE (not extracted text)
        # If file attachment is unavailable, falls back to extracted text automatically
        result_dict = regex_result.dict()
        if OPENROUTER_API_KEY:
            print("   🤖 Running LLM checker (reading original file)...")
            missing       = find_missing_fields(result_dict)
            fallback_text = extract_text(str(save_path))   # used only if file attachment fails
            print(f"   Fields to fix: {list(missing.keys())}")
            # ↓ original file path passed — LLM reads the real file, not extracted text
            llm_fixes = call_openrouter(
                prompt        = build_checker_prompt(missing),
                filepath      = str(save_path),
                fallback_text = fallback_text,
            )
            if llm_fixes:
                result_dict = merge_llm_fixes(result_dict, llm_fixes)
                print("   LLM merge done ✅")
            else:
                print("   LLM returned nothing — keeping regex result")
        else:
            print("   ⚠️  LLM disabled (set OPENROUTER_API_KEY in .env)")

        # *************Step 3 The exact place where FastAPI sends JSON back to the frontend
        return CVResult(**result_dict)

    except Exception as e:
        print(f"❌  Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    finally:
        if save_path.exists():
            os.remove(save_path)