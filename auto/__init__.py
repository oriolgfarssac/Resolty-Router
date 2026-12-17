"""Auto mode: picks the most cost-effective model that meets a request's requirements.

The classifier only labels what a request needs (task, difficulty, search, output). Deterministic code
decides which models are allowed and able, ranks them by expected cost against a quality floor, and
never moves money: the App quotes and holds only the model it finally sends.
"""
