from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True)
class Hospital:
    hospital_id: str
    hospital_name: str
    region: str | None = None
    contract_date: date | None = None
    source_updated_at: datetime | None = None
    address: str | None = None


@dataclass(frozen=True)
class HospitalInvestigation:
    """Persisted state for the background public-channel investigation."""

    hospital_id: str
    status: str
    attempt_count: int = 0
    error: str = ""
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class EquipmentDelivery:
    hospital_id: str
    product_name: str
    delivery_date: date | None
    quantity: int


@dataclass(frozen=True)
class MarketingMaterial:
    hospital_id: str
    product_name: str
    material_name: str
    quantity: int
    status: str


@dataclass(frozen=True)
class Channel:
    hospital_id: str
    platform: str
    channel_name: str
    url: str


@dataclass(frozen=True)
class ContentItem:
    hospital_id: str
    platform: str
    title: str
    url: str
    description: str
    published_at: date | None
    matched_product: str | None
    relevance_status: str
    evidence: str | None


@dataclass(frozen=True)
class ContentScript:
    content_url: str
    script_text: str
    summary: str
    usage_status: str
    collected_at: date | None


@dataclass(frozen=True)
class EquipmentUsage:
    """Evidence-backed observation about how an equipment item is used."""

    equipment_name: str
    usage_frequency: str
    evidence: str = ""

    @property
    def frequency(self) -> str:
        """Backward-friendly short name for callers displaying the frequency."""

        return self.usage_frequency


@dataclass(frozen=True)
class AnalysisEvidence:
    """A source link for one extracted fact, optionally bounded in a video."""

    category: str
    source_url: str
    quote: str = ""
    start_seconds: float | None = None
    end_seconds: float | None = None
    claim: str = ""

    @property
    def start_timestamp(self) -> float | None:
        return self.start_seconds

    @property
    def end_timestamp(self) -> float | None:
        return self.end_seconds


@dataclass(frozen=True)
class VideoAnalysis:
    """Structured analysis returned for a public video."""

    material_url: str
    analysis_status: str
    analysis_scope: str
    summary: str = ""
    treatments: tuple[str, ...] = ()
    equipment_introduced: tuple[str, ...] = ()
    equipment_usage: tuple[EquipmentUsage, ...] = ()
    care_methods: tuple[str, ...] = ()
    consultation_methods: tuple[str, ...] = ()
    reservation_methods: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    evidence: tuple[AnalysisEvidence, ...] = ()
    error_message: str = ""


@dataclass(frozen=True)
class PublicMaterial:
    """A public website or social-media item kept independently of product matching."""

    hospital_id: str
    platform: str
    title: str
    url: str
    description: str = ""
    published_at: date | datetime | None = None
    checked_at: date | datetime | None = None
    channel_url: str | None = None
    collection_status: str = "available"
    analysis_status: str = "not_applicable"
    analysis_scope: str = "metadata"
    summary: str = ""
    treatments: tuple[str, ...] = ()
    equipment_introduced: tuple[str, ...] = ()
    equipment_usage: tuple[EquipmentUsage, ...] = ()
    care_methods: tuple[str, ...] = ()
    consultation_methods: tuple[str, ...] = ()
    reservation_methods: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    evidence: tuple[AnalysisEvidence, ...] = ()
    analysis_error: str = ""

    @property
    def is_video(self) -> bool:
        return self.platform in {"유튜브", "YouTube"}

    @property
    def video_analysis(self) -> VideoAnalysis | None:
        if not self.is_video and self.analysis_status == "not_applicable":
            return None
        return VideoAnalysis(
            material_url=self.url,
            analysis_status=self.analysis_status,
            analysis_scope=self.analysis_scope,
            summary=self.summary,
            treatments=self.treatments,
            equipment_introduced=self.equipment_introduced,
            equipment_usage=self.equipment_usage,
            care_methods=self.care_methods,
            consultation_methods=self.consultation_methods,
            reservation_methods=self.reservation_methods,
            topics=self.topics,
            evidence=self.evidence,
            error_message=self.analysis_error,
        )


@dataclass(frozen=True)
class FieldChange:
    hospital_id: str
    field_name: str
    old_value: str | None
    new_value: str | None


@dataclass(frozen=True)
class HospitalReview:
    """Internal staff review state used to refine hospital research and proposals."""

    hospital_id: str
    summary: str = ""
    planning_memo: str = ""
    review_status: str = "not_started"
    excluded_channels: tuple[str, ...] = ()
    updated_at: datetime | None = None
