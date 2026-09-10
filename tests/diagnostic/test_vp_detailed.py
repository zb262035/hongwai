import os, sys
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
from _bootstrap import ensure_project_root
ensure_project_root()
import logging
logging.basicConfig(level=logging.DEBUG, format='%(levelname)s %(name)s %(message)s')

from app.managers.voiceprint_manager import VoiceprintManager
vp = VoiceprintManager(user_manager=None)
print(f"\nBefore load_model: campplus_model={vp.campplus_model}, device={vp.device}")

try:
    vp.load_model()
except Exception as e:
    print(f"EXCEPTION during load_model: {e}")
    import traceback; traceback.print_exc()

print(f"\nAfter load_model: campplus_model={vp.campplus_model is not None}, wespeaker_model={vp.wespeaker_model is not None}")
print(f"campplus_model value: {vp.campplus_model}")
