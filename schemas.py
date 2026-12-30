from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class BandEventExtraction(BaseModel):
    match_type: Literal["DIRECT_BAND_EVENT", "PERFORMING_ARTS_LEAD", "IRRELEVANT"] = Field(
        description=(
            "DIRECT_BAND_EVENT: explicitly mentions Battle/War of Bands, Livewire, or a live band competition. "
            "PERFORMING_ARTS_LEAD: announces college fest dates, Performing Arts / Music / Cultural registrations open, "
            "rulebooks, or event lineups where a Battle of Bands is likely a subcategory. "
            "IRRELEVANT: memes, aftermovies, pure dance/fashion/sports/tech-only posts."
        )
    )
    college_name: Optional[str] = None
    fest_name: Optional[str] = None
    event_name: Optional[str] = None
    event_date: Optional[str] = Field(None, description="YYYY-MM-DD if determinable")
    registration_deadline: Optional[str] = Field(None, description="YYYY-MM-DD if determinable")
    registration_fee_inr: Optional[str] = Field(None, description="e.g. '600 per band' or 'Free'")
    band_size: Optional[str] = Field(None, description="e.g. '4-7 members'")
    time_limit: Optional[str] = Field(None, description="e.g. '10+2 mins'")
    prize_pool: Optional[str] = None
    registration_link: Optional[str] = None
    contact_info: Optional[str] = None
    missing_critical_fields: List[str] = Field(
        default_factory=list,
        description="Auto-populated in code.",
    )