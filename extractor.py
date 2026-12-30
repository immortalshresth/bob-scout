import os
from typing import List
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image
from schemas import BandEventExtraction

load_dotenv()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

CRITICAL_FIELDS = [
    "event_date",
    "registration_deadline",
    "registration_fee_inr",
    "band_size",
    "registration_link",
]


def analyze_post(
    college_hint: str,
    caption: str,
    post_date: str,
    image_paths: List[str],
    bio_context: str = "",
    dm_reply_text: str | None = None,
    previous_json: dict | None = None,
) -> BandEventExtraction:
    prompt = f"""
You are an event intelligence extractor for Mumbai/Navi Mumbai college Battle of Bands competitions.
Account / College hint: {college_hint}
Post published date: {post_date}

Instagram Caption:
\"\"\"{caption}\"\"\"
"""
    if bio_context:
        prompt += f"""
Text & links extracted from the club's Instagram Bio / Registration Link:
\"\"\"{bio_context[:4000]}\"\"\"
"""
    if previous_json and dm_reply_text:
        prompt += f"""
Previously extracted data:
{previous_json}

Club DM Reply:
\"\"\"{dm_reply_text}\"\"\"

Merge the DM reply into the previous data. If they confirm there is NO Battle of Bands, set match_type to IRRELEVANT.
If they confirm there IS a Battle of Bands, set match_type to DIRECT_BAND_EVENT and fill in the details.
"""
    prompt += (
        "\nInspect all attached posters, caption, and bio link context carefully. "
        "Note: College fests often list Battle of Bands as a subcategory under 'Performing Arts', 'Music', or 'Cultural Events'. "
        "If the post announces fest/Performing Arts registrations or events are live without explicitly naming Battle of Bands, "
        "classify it as PERFORMING_ARTS_LEAD (unless it is clearly dance-only, sports-only, or tech-only). "
        "Resolve relative dates using the post published date. Never guess unknown values; leave them null."
    )

    contents: list = [prompt]
    for path in image_paths:
        contents.append(Image.open(path))

    response = None
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=BandEventExtraction,
                    temperature=0.1,
                ),
            )
            break
        except errors.APIError as e:
            if e.code in (429, 503) and attempt < 2:
                wait_s = 20 * (attempt + 1)
                print(f"     [RATE LIMIT {e.code}] Waiting {wait_s}s...")
                time.sleep(wait_s)
            else:
                raise

    result = BandEventExtraction.model_validate_json(response.text)
    result.missing_critical_fields = [
        f for f in CRITICAL_FIELDS if not getattr(result, f)
    ]
    return result


def draft_dm_message(event: BandEventExtraction) -> str:
    missing = ", ".join(event.missing_critical_fields)
    if event.match_type == "PERFORMING_ARTS_LEAD":
        task = (
            f"We saw their Performing Arts / fest registration post for {event.fest_name or 'their fest'}. "
            f"Ask politely if they have a Battle of Bands category this year, and if yes, ask for: {missing}."
        )
    else:
        task = (
            f"We saw their {event.fest_name or ''} {event.event_name or 'Battle of Bands'} post "
            f"and want to register. Ask only for these missing details: {missing}."
        )

    prompt = f"""
Write a short, friendly, natural Instagram DM from a college band member to a Mumbai college cultural club.
Goal: {task}

Rules:
- Maximum 2 short sentences.
- Casual Mumbai college tone (polite, direct, not corporate).
- Vary phrasing naturally. No placeholders, no surrounding quotes.
"""
    resp = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[prompt],
        config=types.GenerateContentConfig(temperature=0.8),
    )
    return resp.text.strip()