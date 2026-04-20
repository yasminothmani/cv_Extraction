# 🎓 CV Extraction Demo — FastAPI + HTML/JS

```
cv_demo/
├── backend/
│   ├── app.py            ← FastAPI server (extraction pipeline)
│   └── requirements.txt  ← Python dependencies
├── frontend/
│   └── index.html        ← web page (pure HTML/CSS/JS, no framework)
└── uploads/              ← temp folder, files are deleted after extraction
```

---

## ▶️ How to Run

### Step 1 — Install Python dependencies

```bash
cd backend
pip install -r requirements.txt
```

### Step 2 — Start the FastAPI server

```bash
uvicorn app:app --reload
```

You should see:

```
INFO:     Uvicorn running on http://127.0.0.1:8000
```

**🔑 Key FastAPI bonus** — open these in your browser:

- `http://localhost:8000/docs` → Swagger UI (interactive, try the API live)
- `http://localhost:8000/redoc` → ReDoc (clean documentation)

These are generated **automatically** from the code — no extra work needed.

### Step 3 — Open the frontend

Open `frontend/index.html` directly in your browser.
No server needed for the frontend — it's plain HTML.

### Step 4 — Upload a CV

Drag and drop a PDF or DOCX and watch the form fill itself.

---

## 🧠 Key Concepts to Explain

### Data flow

```
User picks a file
      │
      ▼  fetch('http://localhost:8000/extract', { method:'POST', body: FormData })
FastAPI receives the file
      │
      ▼  extract_text() → segment() → regex extractors
      │
      ▼  return CVResult(...)   ← Pydantic model → auto-serialized to JSON
Browser gets JSON response
      │
      ▼  fillForm(cvData)
Each JSON key → document.getElementById('...').value = cvData.key
```

### Why FastAPI over Flask?

| Feature             | Flask       | FastAPI                      |
| ------------------- | ----------- | ---------------------------- |
| Auto docs (Swagger) | ❌ manual   | ✅ automatic at `/docs`      |
| Type validation     | ❌ manual   | ✅ via Pydantic models       |
| Async support       | limited     | ✅ built-in                  |
| Response schema     | ❌ implicit | ✅ `response_model=CVResult` |
| Good for teaching   | ✅ simpler  | ✅ shows best practices      |

### Pydantic models

FastAPI uses Pydantic models (`BaseModel`) to:

1. **Validate** the response structure before sending it
2. **Document** it automatically in Swagger
3. Make the code **self-documenting**

```python
class CVResult(BaseModel):
    name:       Optional[str] = None
    contact:    ContactInfo   = ContactInfo()
    skills:     List[str]     = []
    experience: List[ExperienceEntry] = []
    # ...
```

### Why CORS?

The frontend (opened from file system) and backend (port 8000) are different "origins".
Browsers block this by default. We fix it with:

```python
app.add_middleware(CORSMiddleware, allow_origins=["*"], ...)
```

In production you'd replace `"*"` with your actual frontend domain.

### `python-multipart`

FastAPI requires this package to handle `multipart/form-data` (file uploads).
Without it, the `/extract` endpoint silently fails.

---

## 🔌 API Reference

### `GET /health`

```json
{ "status": "ok", "message": "Server is running" }
```

### `POST /extract`

- Field: `file` (multipart/form-data)
- Accepts: `.pdf`, `.docx`, `.txt`

Example response:

```json
{
  "name": "Amira othmani",
  "contact": {
    "email": "amira@email.com",
    "phone": "+216 12 345 678",
    "linkedin": "https://linkedin.com/in/amira-bs",
    "github": null,
    "location": "Tunis, Tunisia"
  },
  "skills": ["Python", "Power BI", "TensorFlow"],
  "experience": [
    {
      "title": "Data Science Intern",
      "company": "MPsoft",
      "start_date": "June 2023",
      "end_date": "August 2023",
      "description": "Built ETL pipelines and Power BI dashboards..."
    }
  ],
  "education": [
    {
      "degree": "Master",
      "field": "Computer Engineering",
      "institution": "Sup Galilée",
      "start_date": "2023",
      "end_date": "2025"
    }
  ],
  "spoken_languages": [
    { "language": "French", "level": "Native" },
    { "language": "English", "level": "Fluent" }
  ],
  "seniority_level": null,
  "years_of_experience": null
}
```

---

## 🛠 Want to Add the LLM Checker?

Add this to `app.py` inside `run_pipeline()` before the `return`:

```python
import requests as http_req, json, re as re2

OPENROUTER_KEY = ''  # get free key at openrouter.ai

if OPENROUTER_KEY:
    result_dict = result.dict()
    missing = {k: v for k, v in result_dict.items() if not v}
    if missing:
        # call OpenRouter with raw text + missing fields
        # merge fixes back → see the Colab notebook for full code
        pass
```

The full `find_missing_fields` / `build_checker_prompt` / `merge_llm_fixes`
functions are in the Colab notebook — copy them directly into `app.py`.
