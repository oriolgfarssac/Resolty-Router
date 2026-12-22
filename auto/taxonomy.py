"""Labels shared by the classifier, the ranking and the datasets."""

TASKS = ("conversation", "writing", "transform", "support", "creative", "coding", "math_reasoning",
         "research", "document_analysis", "data_analysis")
# Dataset codes, kept short so the hand-written files stay readable.
TASK_CODES = {"conv": "conversation", "write": "writing", "xform": "transform", "support": "support",
              "creative": "creative", "code": "coding", "math": "math_reasoning", "research": "research",
              "doc": "document_analysis", "data": "data_analysis"}
# The five values usage_events.task_category accepts (App migration 20261120150000).
CATEGORY = {"conversation": "general", "writing": "writing", "transform": "writing", "support": "writing",
            "creative": "writing", "coding": "coding", "math_reasoning": "analysis", "research": "research",
            "document_analysis": "analysis", "data_analysis": "analysis"}
DIFFICULTIES = (1, 2, 3, 4)
SEARCH = ("none", "optional", "required")
SEARCH_CODES = {"n": "none", "o": "optional", "r": "required"}
OUTPUTS = ("text", "file", "image")
OUTPUT_CODES = {"t": "text", "f": "file", "i": "image"}
REASONING = ("none", "low", "high")
# How much a reply thinks, on Resolty's own scale; each model maps it to the values its provider documents.
EFFORTS = ("minimal", "low", "medium", "high")
ATTACHMENTS = ("image", "pdf", "office", "text_file")
# The registry capability each attachment kind needs.
ATTACHMENT_CAPABILITY = {"image": "image", "pdf": "pdf", "office": "office", "text_file": "text_file"}
LANGUAGES = ("en", "es", "ca", "other")

TASK_LABEL = {"conversation": "Conversation", "writing": "Writing", "transform": "Rewriting", "support": "Customer support",
              "creative": "Creative writing", "coding": "Coding", "math_reasoning": "Maths and reasoning",
              "research": "Research", "document_analysis": "Document analysis", "data_analysis": "Data analysis"}
DIFFICULTY_LABEL = {1: "simple", 2: "standard", 3: "demanding", 4: "expert"}


TECHNICAL = {"coding", "math_reasoning", "data_analysis"}


def effort_for(task, difficulty):
    """Thinking for the reply: a simple request barely thinks, so its first word comes fast; an expert one thinks
    in full. Demanding code, maths and data work think in full too, since their answers rest on getting it right."""
    if difficulty >= 4 or (difficulty >= 3 and task in TECHNICAL):
        return "high"
    return {1: "minimal", 2: "low", 3: "medium"}[difficulty]


def reasoning_for(task, difficulty):
    """Reasoning depth follows the task and level; V1 keeps each model's registry effort and uses this only for cost."""
    if difficulty >= 4 or (difficulty >= 3 and task in {"coding", "math_reasoning", "data_analysis"}):
        return "high"
    return "low" if difficulty >= 2 else "none"
