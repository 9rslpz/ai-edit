from .asr import Asr
from .audio_events import AudioEvents
from .base import Analyzer
from .embed import Embed
from .motion import Motion
from .objects import Objects
from .prep import Audio16k, Proxy
from .quality import Quality
from .rhythm import Beats, Loudness
from .shots import Shots
from .vad import Vad

# Порядок = порядок запуска; depends_on должен ссылаться только на стадии выше по списку
STAGES: list[Analyzer] = [Audio16k(), Proxy(), Vad(), Asr(), Shots(), Embed(), AudioEvents(), Beats(), Loudness(),
                          Motion(), Objects(), Quality()]
