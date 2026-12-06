"""All tunable values in one place. Nothing else in the package hard-codes a threshold."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class WatermarkConfig:
    # Region of the photo searched first for the SEC overlay box (fractions of width/height).
    # Sample photos: box at x 52-98 %, y 89-98 %.
    crop_x0: float = 0.40
    crop_y0: float = 0.80
    # If the crop gives no "Task" line, OCR lines found anywhere below this height are also tried.
    fallback_y0: float = 0.60


@dataclass
class LocationConfig:
    pass_m: float = 10.0          # PASS <= 10 m
    near_m: float = 30.0          # FAIL_NEAR <= 30 m, FAIL_FAR above
    no_equipment_reject_m: float = 50.0
    # The prompt's approximation constants (kept so results can be compared with the prompt).
    lat_m_per_deg: float = 111320.0
    lng_m_per_deg: float = 101000.0
    # "haversine" or "prompt" - which distance drives the decision.
    method: str = "haversine"


@dataclass
class PhotoConfig:
    model_copy_long_side: int = 1280   # resized copy sent to the model
    crop_pad: float = 0.35             # padding around OCR boxes when cutting crops
    blur_min: float = 40.0             # variance of Laplacian below this = blurry
    dark_max: float = 35.0             # mean luminance below this = too dark
    barcode_upscale: bool = True       # retry zxing on a 2x copy when nothing decodes
    require_manifest: bool = False     # True: a ticket without a photo list in its input JSON is incomplete
    run_full_ocr: bool = True


@dataclass
class QuestionPolicy:
    # Which questions are required comes from survey_definitions.json (per task type).
    # strict_missing=True ignores the definition: every master-list question is required.
    strict_missing: bool = False
    # An automatic approve needs an APPROVED survey definition for the task type.
    allow_approve_with_unapproved_definition: bool = False


@dataclass
class DecisionConfig:
    confidence: dict = field(default_factory=lambda: {
        "D1": 0.95, "D1B": 0.70, "D1C": 0.60, "D2": 0.95, "D3": 0.95, "D5": 0.90, "D6": 0.90,
        "D7": 0.90, "D7B": 0.80, "D8": 0.85, "D9": 0.85, "D10": 0.85, "D11": 0.80, "D12": 0.75,
        "D13": 0.75, "D14": 0.70, "D15": 0.80, "D16": 0.70, "D17": 0.75, "D18": 0.80,
        "D20": 0.80, "D21": 0.70, "D19": 0.90,
    })
    blurry_penalty: float = 0.20
    obscured_penalty: float = 0.10
    floor: float = 0.10


@dataclass
class ModelConfig:
    base_url: str = "http://localhost:8000/v1"   # any OpenAI-compatible server (vLLM, SGLang)
    # The one model this release is written and tuned for. Use the name the server publishes
    # (for example the FP8 build "Qwen/Qwen3-VL-235B-A22B-Instruct-FP8"); pass --model to override.
    model: str = "Qwen/Qwen3-VL-235B-A22B-Instruct"
    api_key: str = "EMPTY"
    timeout_s: float = 150.0
    # The v2 answer (components, every terminal and cable route, observations) is longer than v1's.
    max_tokens: int = 4096
    # Greedy decoding: the same ticket gives the same answer (needed for audit and shadow comparison).
    # Qwen's general chat settings (0.7 / 0.8 / 20 / presence 1.5) are for open-ended text; a presence
    # penalty would push the model away from repeating file names and enum values that JSON needs.
    temperature: float = 0.0
    top_p: float | None = None
    top_k: int | None = None
    presence_penalty: float | None = None
    seed: int | None = 0
    # "json_schema" (OpenAI-style response_format), "structured_outputs" (vLLM 0.12+ field),
    # "guided_json" (vLLM before 0.12; removed in 0.12) or "none"
    structured_output: str = "json_schema"
    # Photos: every distinct photo is sent, resized so that all of them fit the image-token budget.
    # Qwen3-VL uses one visual token per 32x32 pixels: a 1280x960 photo is about 1,200 tokens.
    image_token_budget: int = 36000
    max_long_side: int = 1280          # never larger than the model copy written at pre-processing
    min_long_side: int = 640           # never smaller; below this, low-priority photos are left out instead
    max_photos: int = 60               # hard cap on photos per call
    duplicate_bits: int = 4            # dHash distance at or below which two photos count as the same picture
    jpeg_quality: int = 85
    # Adaptive concurrency (AIMD): start, floor, ceiling, latency target.
    start_concurrency: int = 4
    min_concurrency: int = 1
    max_concurrency: int = 64
    target_p95_s: float = 45.0
    retries: int = 2


@dataclass
class FrameworkConfig:
    """SEC's proposed AI-Based Quality Assurance framework (Meter_Maintenance_Phase_2_1_1).

    Every value here is a proposal awaiting SEC's technical approval and validation (framework section 9).
    """
    # Worst first: the worst outcome among all findings is the ticket outcome.
    outcome_order: list = field(default_factory=lambda: [
        "hold_suspected_hazard", "human_review", "return_for_correction", "request_more_evidence", "approve"])
    # Components that must be documented for approval (section 3; "where applicable" items are not here).
    # current_transformers is added automatically for CT meters. A survey definition may override this list.
    required_components: list = field(default_factory=lambda: [
        "meter_box", "meter", "circuit_breaker", "utility_terminals", "customer_terminals",
        "utility_cables", "customer_cables"])
    # Evidence views that must be present (section 2). Close-ups and cable routes are enforced through the
    # component and connection records instead.
    required_views: list = field(default_factory=lambda: ["exterior_overall", "interior_overall"])
    # Confidence a model observation needs before it alone returns or holds a ticket. Below it, a suspected
    # hazard goes to human review and any other defect is recorded as a flag. Set after validation.
    act_confidence: str = "high"
    # Task types whose after-photos must show each defect corrected (section 6).
    correction_tasks: list = field(default_factory=lambda: [
        "METER MAINTENANCE", "IMPROVE AND EXTRACT", "METER REPLACEMENT"])
    # A yellow (non-critical) question that fails is recorded as a flag, not a return.
    yellow_is_flag: bool = True


@dataclass
class SortConfig:
    """Where `--sort-to` puts each ticket (sorting.py). Outcomes come from outcome.py."""
    folders: dict = field(default_factory=lambda: {
        "approve": "pass",
        "return_for_correction": "fail",
        "request_more_evidence": "referral",
        "hold_suspected_hazard": "referral",
        "human_review": "referral",
    })
    retry_folder: str = "retry"          # result not final: the photo review failed or did not run
    simulated_folder: str = "simulated"  # mock runs, kept apart from real results
    mode: str = "copy"                   # "copy" keeps the original ticket folder; "move" moves it


@dataclass
class Config:
    watermark: WatermarkConfig = field(default_factory=WatermarkConfig)
    location: LocationConfig = field(default_factory=LocationConfig)
    photo: PhotoConfig = field(default_factory=PhotoConfig)
    questions: QuestionPolicy = field(default_factory=QuestionPolicy)
    decision: DecisionConfig = field(default_factory=DecisionConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    framework: FrameworkConfig = field(default_factory=FrameworkConfig)
    sorting: SortConfig = field(default_factory=SortConfig)
    workers: int = 0   # photo worker processes; 0 = number of CPU cores


DEFAULT = Config()


# Meter serial device codes (characters 6-8 of the 16-character serial).
DEVICE_CODES = {
    "205": {"type": "Smart CT-VT Meter", "ct": True, "max_breaker_a": None},
    "206": {"type": "Smart CT Meter", "ct": True, "max_breaker_a": None},
    "207": {"type": "Smart Direct Meter 160A", "ct": False, "max_breaker_a": 160},
    "208": {"type": "Smart Direct Meter 100A", "ct": False, "max_breaker_a": 100},
    "210": {"type": "Special type", "ct": None, "max_breaker_a": None},
}

# IFS METER_TYPE values -> CT or direct. Extend as new values appear.
METER_TYPE_MAP = {
    "SMD": "direct", "DIRECT": "direct", "SMART DIRECT": "direct",
    "SMCT": "ct", "CT": "ct", "SMCTVT": "ct", "CTVT": "ct",
}
