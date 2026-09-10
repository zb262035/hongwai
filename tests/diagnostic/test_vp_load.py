import os
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
from _bootstrap import ensure_project_root
ensure_project_root()
from app.managers.voiceprint_manager import VoiceprintManager
vp = VoiceprintManager(user_manager=None)
vp.load_model()
print(f"campplus_model: {vp.campplus_model is not None}")
print(f"wespeaker_model: {vp.wespeaker_model is not None}")
print(f"device: {vp.device}")
