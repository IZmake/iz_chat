# API for LLM chat.
# - Supports batch of multiple images
# - Uses standard clip.tokenize mechanism like TextGenerate
# - Parameters from request override cached values (no restart needed)
# - _is_chat_generating flag allows workflow to wait for chat generation

import json
import random
import time
import sys
import re
import asyncio
import base64
import io
import threading
import torch
from tqdm import tqdm

from server import PromptServer
from aiohttp import web

import comfy.utils
import comfy.model_management
import comfy.model_prefetch
import comfy.text_encoders.llama

# Dev mode: True = verbose debug logs (server + browser; browser reads this flag
# from /iz_chat/status). False = operational logs only (generation, errors, tqdm, cfg cached).
dev = False

# Monkey-patch of comfy BaseGenerate.generate: fixes MRoPE position ids for Qwen-VL,
# guards logits against NaN/Inf, and reuses decode buffers for dynamic VRAM graphs.
def patched_generate(self, embeds=None, do_sample=True, max_length=256, temperature=1.0,
                     top_k=50, top_p=0.9, min_p=0.0, repetition_penalty=1.0, seed=42,
                     stop_tokens=None, initial_tokens=[], execution_dtype=None,
                     min_tokens=0, presence_penalty=0.0, initial_input_ids=None,
                     position_ids=None, deepstack_embeds=None, visual_pos_masks=None,
                     embeds_info=None):

    from comfy.text_encoders.llama import penalty_active
    device = embeds.device

    if stop_tokens is None:
        stop_tokens = self.model.config.stop_tokens

    if execution_dtype is None:
        if comfy.model_management.should_use_bf16(device):
            execution_dtype = torch.bfloat16
        else:
            execution_dtype = torch.float32
    embeds = embeds.to(execution_dtype)

    if embeds.ndim == 2:
        embeds = embeds.unsqueeze(0)

    max_cache_len = embeds.shape[1] + max_length
    past_key_values = self.init_kv_cache(embeds.shape[0], max_cache_len, device, execution_dtype)

    generator = torch.Generator(device=device).manual_seed(seed) if do_sample else None

    generated_token_ids = []
    # ProgressBar is only valid inside a real workflow execution. Outside a prompt
    # comfy.utils.ProgressBar sends WS "progress" events with a stale prompt_id/node_id,
    # which breaks other nodes' previews on the frontend. Chat UI progress comes from
    # /iz_chat/progress polling instead.
    pbar = None
    try:
        from comfy_execution.utils import get_executing_context
        if get_executing_context() is not None:
            pbar = comfy.utils.ProgressBar(max_length)
    except Exception:
        pbar = None

    is_mrope = (
        getattr(self.model.config, 'rope_dims', None) is not None or
        getattr(self.model.config, 'interleaved_mrope', False)
    )
    if not is_mrope:
        model_names = (type(self).__name__ + type(self.model).__name__).lower()
        if "qwen" in model_names and "vl" in model_names:
            is_mrope = True

    orig_pos_ndim = 3 if is_mrope else 1
    max_pos = None
    prefill_position_ids = position_ids

    if position_ids is not None:
        orig_pos_ndim = position_ids.shape[0]
        max_pos = int(position_ids.max())
    elif is_mrope:
        seq_len = embeds.shape[1]
        prefill_position_ids = torch.arange(seq_len, device=device).unsqueeze(0).repeat(3, 1)
        max_pos = seq_len - 1

    compile_allocations = getattr(self.model, "graph_dynamic_vbar_blocks", False) and \
                          comfy.model_prefetch.malloc_graph_enabled(device)
    decode_buffers = None
    if compile_allocations and not comfy.model_management.args.disable_cuda_graphs:
        # Reuse preallocated decode buffers so model.forward doesn't capture a new
        # CUDA graph with None instead of real tensors on every step.
        init_decode_buffers = getattr(self.model, "init_decode_buffers", None)
        if init_decode_buffers is not None:
            decode_buffers = init_decode_buffers(embeds.shape[0], device, execution_dtype)

    decode_tokens = torch.empty((embeds.shape[0], 1), dtype=torch.long, device=device)
    penalize = penalty_active(repetition_penalty, presence_penalty)
    penalty_mask = None

    current_input_ids = initial_input_ids
    for step in tqdm(range(max_length), desc="Generating tokens"):
        if step > 0:
            if compile_allocations:
                comfy.model_prefetch.malloc_graph_begin(device)
            embeds = self.model.embed_tokens(decode_tokens).to(execution_dtype)
            current_input_ids = decode_tokens if initial_input_ids is not None else None

            if max_pos is not None:
                next_pos = max_pos + step
                position_ids = torch.full((orig_pos_ndim, 1), next_pos, device=device, dtype=torch.long)
            else:
                position_ids = None
        else:
            position_ids = prefill_position_ids

        extra = {}
        if decode_buffers is not None:
            extra["decode_buffers"] = decode_buffers
        if step == 0 and deepstack_embeds is not None:
            extra["deepstack_embeds"] = deepstack_embeds
            extra["visual_pos_masks"] = visual_pos_masks

        x, _, past_key_values = self.model.forward(
            None,
            embeds=embeds,
            attention_mask=None,
            past_key_values=past_key_values,
            input_ids=current_input_ids,
            position_ids=position_ids,
            **extra,
            embeds_info=(embeds_info if step == 0 else None),
        )
        logits = self.logits(x)[:, -1]

        if torch.isnan(logits).any() or torch.isinf(logits).any():
            logits = torch.nan_to_num(logits, nan=0.0, posinf=0.0, neginf=0.0)

        if penalty_mask is None and do_sample and penalize:
            penalty_mask = torch.zeros((logits.shape[-1],), dtype=torch.bool, device=device)
            if len(initial_tokens) > 0:
                penalty_mask.index_fill_(0, torch.tensor(initial_tokens, device=device), True)

        next_token = self.sample_token(
            logits, temperature, top_k, top_p, min_p, repetition_penalty, [],
            generator, do_sample=do_sample, presence_penalty=presence_penalty,
            penalty_mask=penalty_mask,
        )

        decode_tokens.copy_(next_token)
        if penalty_mask is not None:
            penalty_mask.index_fill_(0, decode_tokens[0], True)

        del next_token, logits, x, embeds, position_ids

        if step > 0 and compile_allocations:
            # Releases the buffers allocated during forward (pair of malloc_graph_begin)
            comfy.model_prefetch.malloc_graph_end()

        token_id = decode_tokens[0].item()
        generated_token_ids.append(token_id)

        if pbar is not None:
            pbar.update(1)

        if token_id in stop_tokens:
            break

    return generated_token_ids

comfy.text_encoders.llama.BaseGenerate.generate = patched_generate
if dev:
    print("[iz_chat API] Final Monkey-patch applied: MRoPE fix + NaN/Inf protection")

routes = PromptServer.instance.routes

_cached_clip = None
_cached_params = {
    'max_length': 512,
    'temperature': 0.7,
    'top_k': 64,
    'top_p': 0.95,
    'repetition_penalty': 1.05,
    'seed': 777,
    'max_image_mp': 1.0,
    'token_limit': 4096,
}

_progress = {
    'active': False,
    'stage': '',
    'tokens_current': 0,
    'tokens_total': 0,
    'speed': 0.0,
    'elapsed': 0.0,
}

_is_chat_generating = False
_generating_lock = threading.Lock()

_workflow_running = False
_workflow_lock = threading.Lock()

def is_chat_generating():
    global _is_chat_generating
    with _generating_lock:
        return _is_chat_generating

def _set_generating(value):
    global _is_chat_generating
    with _generating_lock:
        _is_chat_generating = value
    print(f"[iz_chat API] _is_chat_generating = {value}")

def set_workflow_running(value):
    global _workflow_running
    with _workflow_lock:
        _workflow_running = value
    print(f"[iz_chat API] _workflow_running = {value}")

def is_workflow_running():
    global _workflow_running
    with _workflow_lock:
        return _workflow_running

def set_clip_model(clip):
    global _cached_clip
    _cached_clip = clip
    if clip is not None:
        tokenizer = getattr(clip, 'tokenizer', None)
        clip_name = getattr(tokenizer, 'clip_name', 'unknown') if tokenizer else 'unknown'
        if dev:
            print(f"[iz_chat API] CLIP cached: {type(clip).__name__}, clip_name={clip_name}")

def get_clip_model():
    return _cached_clip

# --- VRAM release modes for the cached chat VLM -----------------------------
# The chat VLM is loaded outside any workflow, so ComfyUI's automatic model
# eviction does not reliably free it when a workflow later needs the VRAM.
# These modes control when iz_chat force-releases it instead:
#   "auto"          (default) keep the VLM in VRAM for fast consecutive chats,
#                     but release it right before ANY workflow loads its own
#                     models (works with or without an iz_chat node in the graph).
#                     The VLM is reloaded automatically on the next chat message.
#   "after_message" release the VLM immediately after every chat response.
#   "never"         never release (legacy behaviour; may squeeze workflows).
_vram_mode = "auto"
_vram_mode_lock = threading.Lock()

def set_vram_mode(mode):
    global _vram_mode
    if mode not in ("auto", "after_message", "never"):
        return
    with _vram_mode_lock:
        _vram_mode = mode

def get_vram_mode():
    with _vram_mode_lock:
        return _vram_mode

def _release_chat_vlm(reason=""):
    """Force-unload the cached chat VLM from GPU so workflows get full VRAM.
    Safe no-op when the model is not resident; never raises."""
    try:
        clip = _cached_clip
        if clip is None:
            return False
        patcher = getattr(clip, "patcher", None)
        if patcher is None:
            return False
        mm = comfy.model_management
        resident = any(getattr(lm, "model", None) is patcher
                       for lm in getattr(mm, "current_loaded_models", []))
        if not resident:
            return False
        mm.unload_model_and_clones(patcher)
        if dev:
            print(f"[iz_chat API] Released chat VLM from GPU ({reason})")
        return True
    except Exception as e:
        if dev:
            print(f"[iz_chat API] _release_chat_vlm error: {e}")
        return False

def _maybe_release_vlm_for_load(models):
    """Called before every load_models_gpu(): in "auto" mode, release the chat
    VLM when a workflow is about to load its own models so it gets the VRAM."""
    if get_vram_mode() != "auto":
        return
    if is_chat_generating():
        return  # never interfere with an in-flight chat generation
    clip = _cached_clip
    if clip is None:
        return
    patcher = getattr(clip, "patcher", None)
    if patcher is None:
        return
    for m in (models or []):
        if m is patcher:
            return  # the VLM itself is being loaded - keep it
    _release_chat_vlm(reason="workflow is loading models")

_original_load_models_gpu = None

def _install_vram_release_hook():
    """Wrap comfy.model_management.load_models_gpu so any model load can first
    free the chat VLM. Every ComfyUI call site uses the module-qualified form,
    so this catches all of them. Runs in the same thread as the load (no races),
    and any error is swallowed - model loading always proceeds unchanged."""
    global _original_load_models_gpu
    if _original_load_models_gpu is not None:
        return
    mm = comfy.model_management
    _original_load_models_gpu = mm.load_models_gpu

    def hooked_load_models_gpu(models, *args, **kwargs):
        try:
            _maybe_release_vlm_for_load(models)
        except Exception:
            pass
        return _original_load_models_gpu(models, *args, **kwargs)

    mm.load_models_gpu = hooked_load_models_gpu

_install_vram_release_hook()

def set_gen_params(**kwargs):
    global _cached_params
    _cached_params.update(kwargs)

def resize_image_to_mp(img, max_mp, target_size=None):
    from PIL import Image
    import math

    W, H = img.size
    current_mp = (W * H) / 1_000_000

    if max_mp > 0 and current_mp > max_mp:
        scale = math.sqrt(max_mp / current_mp)
        new_W = max(1, int(W * scale))
        new_H = max(1, int(H * scale))
        img = img.resize((new_W, new_H), Image.LANCZOS)
        print(f"[iz_chat API] Downscale: {W}x{H} ({current_mp:.2f} MP) -> {new_W}x{new_H}")
    else:
        new_W, new_H = W, H

    if target_size is not None:
        tW, tH = target_size
        if (new_W, new_H) != (tW, tH):
            canvas = Image.new("RGB", (tW, tH), (0, 0, 0))
            offset_x = (tW - new_W) // 2
            offset_y = (tH - new_H) // 2
            canvas.paste(img, (offset_x, offset_y))
            img = canvas

    return img

def decode_image_from_base64(b64_data, max_mp=1.0):
    import numpy as np
    from PIL import Image, ImageOps

    if not b64_data:
        return None

    b64_list = [b64_data] if isinstance(b64_data, str) else list(b64_data)
    print(f"[iz_chat API] Decoding {len(b64_list)} images, max_image_mp={max_mp}")

    decoded_images = []
    for i, b64 in enumerate(b64_list):
        if not b64:
            continue
        try:
            if ',' in b64:
                b64 = b64.split(',', 1)[1]

            img_bytes = base64.b64decode(b64)
            img = Image.open(io.BytesIO(img_bytes))
            img = ImageOps.exif_transpose(img)
            img = img.convert("RGB")

            print(f"[iz_chat API] Image {i+1}: {img.size}")

            img = resize_image_to_mp(img, max_mp)
            decoded_images.append(img)
        except Exception as e:
            print(f"[iz_chat API] Image {i+1} error: {e}")
            continue

    if not decoded_images:
        return None

    if len(decoded_images) == 1:
        img_np = np.array(decoded_images[0]).astype(np.float32) / 255.0
        result = torch.from_numpy(img_np).unsqueeze(0)
        print(f"[iz_chat API] 1 image: shape={tuple(result.shape)}")
        return result

    sizes = [img.size for img in decoded_images]
    unique_sizes = set(sizes)

    print(f"[iz_chat API] Image sizes: {sizes}")

    if len(unique_sizes) == 1:
        tensors = []
        for img in decoded_images:
            img_np = np.array(img).astype(np.float32) / 255.0
            tensors.append(torch.from_numpy(img_np))
        result = torch.stack(tensors, dim=0)
        print(f"[iz_chat API] Batch (same size): shape={tuple(result.shape)}")
        return result

    max_W = max(img.size[0] for img in decoded_images)
    max_H = max(img.size[1] for img in decoded_images)
    print(f"[iz_chat API] Resizing all to max size: {max_W}x{max_H}")

    tensors = []
    for i, img in enumerate(decoded_images):
        if img.size != (max_W, max_H):
            img = resize_image_to_mp(img, max_mp=0, target_size=(max_W, max_H))
        img_np = np.array(img).astype(np.float32) / 255.0
        tensors.append(torch.from_numpy(img_np))

    result = torch.stack(tensors, dim=0)
    print(f"[iz_chat API] Batch (different sizes, padding): shape={tuple(result.shape)}")
    return result

class TqdmInterceptor:
    PATTERN = re.compile(
        r'(\d+)/(\d+)\s+\[[\d:]+<[\d:]+,\s*([\d.]+)\s*(?:it/s|s/it)\]'
    )

    def __init__(self, original_stderr):
        self.original = original_stderr
        self.buffer = ""
        self.start_time = time.time()

    def write(self, text):
        self.original.write(text)
        self.buffer += text
        if len(self.buffer) > 2000:
            self.buffer = self.buffer[-500:]
        self._parse()

    def _parse(self):
        global _progress
        matches = self.PATTERN.findall(self.buffer)
        if matches:
            current_s, total_s, speed_s = matches[-1]
            _progress['active'] = True
            _progress['stage'] = 'generating'
            _progress['tokens_current'] = int(current_s)
            _progress['tokens_total'] = int(total_s)
            _progress['speed'] = float(speed_s)
            _progress['elapsed'] = time.time() - self.start_time
            self.buffer = ""

    def flush(self):
        self.original.flush()

    def fileno(self):
        return self.original.fileno()

    def isatty(self):
        return self.original.isatty()

def build_prompt(system_prompt, messages):
    parts = []

    if system_prompt and system_prompt.strip():
        parts.append(f"System: {system_prompt.strip()}")

    for msg in messages:
        role = msg.get('role', 'user')
        content = msg.get('content', '').strip()
        if not content:
            continue

        if role == 'user':
            parts.append(f"User: {content}")
        elif role == 'assistant':
            parts.append(f"Assistant: {content}")
        elif role == 'system':
            parts.append(f"System: {content}")

    parts.append("Assistant:")
    return "\n".join(parts)

def resolve_seed(seed, force_new=False):
    if force_new or not seed or seed == 0:
        return random.randint(1, 0xffffffffffffffff)
    return int(seed)

def _reset_progress(stage=""):
    global _progress
    _progress['active'] = True
    _progress['stage'] = stage
    _progress['tokens_current'] = 0
    _progress['tokens_total'] = int(_cached_params.get('max_length', 512))
    _progress['speed'] = 0.0
    _progress['elapsed'] = 0.0

def _finish_progress():
    global _progress
    _progress['active'] = False

def _install_chat_progress_suppressor():
    """Silence the global progress-bar hook while chat generation is in flight.

    comfy.utils.ProgressBar captures the global hook at construction and fires it on every
    update; main.py's hook forwards each call as a WS "progress" event. With no workflow
    execution in flight the hook falls back to server.last_prompt_id, so any ProgressBar
    created during chat would emit progress with a stale prompt_id. The frontend's
    handleProgress() then pins its active-job pointer to that stale id, which makes the next
    workflow run's "executed" events fail the active-job check and node previews stop
    updating. Events are passed through only when a real execution context exists, so genuine
    workflow progress is never suppressed. Returns the previous hook for the caller to restore.
    """
    original = comfy.utils.PROGRESS_BAR_HOOK
    state = {"logged": False}

    def _guarded_hook(value, total, preview_image, prompt_id=None, node_id=None):
        try:
            from comfy_execution.utils import get_executing_context
            if original is not None and get_executing_context() is not None:
                original(value, total, preview_image, prompt_id, node_id)
            elif dev and not state["logged"]:
                state["logged"] = True
                print("[iz_chat API] Suppressed a stray progress event during chat "
                      "(it would carry a stale prompt_id and break node previews)")
        except Exception:
            pass

    comfy.utils.PROGRESS_BAR_HOOK = _guarded_hook
    return original

def _restore_progress_hook(original):
    comfy.utils.PROGRESS_BAR_HOOK = original

def do_generate_sync(system_prompt, chat_history, image_b64=None,
                     seed_override=None, force_new_seed=False,
                     max_image_mp=None, max_length=None, seed=None):
    global _cached_clip

    if _cached_clip is None:
        return None, None, "CLIP model not loaded. Connect clip to iz_chat_cfg and run workflow."

    _set_generating(True)
    if dev:
        print("[iz_chat API] Generation started, workflow will wait if triggered")

    # Chat generation runs outside any workflow execution, so suppress the progress hook here:
    # without this, ProgressBar events emitted during chat carry a stale prompt_id and wedge the
    # frontend's active-job pointer, breaking node previews on the next workflow run.
    _prev_progress_hook = _install_chat_progress_suppressor()
    try:
        return _do_generate_inner(system_prompt, chat_history, image_b64,
                                  seed_override, force_new_seed,
                                  max_image_mp, max_length, seed)
    finally:
        _restore_progress_hook(_prev_progress_hook)
        _set_generating(False)
        if get_vram_mode() == "after_message":
            _release_chat_vlm(reason="after_message mode")
        if dev:
            print("[iz_chat API] Generation finished, workflow can proceed")

def _do_generate_inner(system_prompt, chat_history, image_b64=None,
                       seed_override=None, force_new_seed=False,
                       max_image_mp=None, max_length=None, seed=None):
    global _cached_clip, _cached_params

    start_time = time.time()
    _reset_progress("tokenizing")

    actual_max_length = int(max_length) if max_length is not None else int(_cached_params.get('max_length', 512))
    actual_max_image_mp = float(max_image_mp) if max_image_mp is not None else float(_cached_params.get('max_image_mp', 1.0))

    image_tensor = None
    if image_b64:
        image_tensor = decode_image_from_base64(image_b64, max_mp=actual_max_image_mp)
        if image_tensor is not None:
            print(f"[iz_chat API] {image_tensor.shape[0]} images ready")

    prompt = build_prompt(system_prompt, chat_history)
    print(f"[iz_chat API] Prompt ({len(prompt)} chars): {prompt[:400]}")

    try:
        tokenize_kwargs = {'min_length': 1, 'skip_template': False}

        if image_tensor is not None:
            tokenize_kwargs['image'] = image_tensor
            print(f"[iz_chat API] clip.tokenize with image={tuple(image_tensor.shape)}, skip_template=False")
        else:
            print(f"[iz_chat API] clip.tokenize without image, skip_template=False")

        tokens = _cached_clip.tokenize(prompt, **tokenize_kwargs)

        if isinstance(tokens, dict):
            if dev:
                print(f"[iz_chat API] Tokens: keys={list(tokens.keys())}")
                for k, v in tokens.items():
                    if hasattr(v, 'shape'):
                        print(f"[iz_chat API]   {k}: shape={tuple(v.shape)}")

    except Exception as e:
        print(f"[iz_chat API] Tokenization error: {e}")
        import traceback
        traceback.print_exc()
        return None, None, f"Tokenization error: {str(e)}"

    if seed is not None and seed != 0:
        actual_seed = int(seed)
    elif seed_override is not None:
        actual_seed = int(seed_override)
    else:
        actual_seed = resolve_seed(_cached_params.get('seed', 777), force_new_seed)

    _progress['tokens_total'] = actual_max_length
    _reset_progress("generating")

    interceptor = TqdmInterceptor(sys.stderr)
    interceptor.start_time = start_time
    old_stderr = sys.stderr
    sys.stderr = interceptor

    try:
        print(f"[iz_chat API] Starting generation (seed={actual_seed}, max_length={actual_max_length})...")
        generated_ids = _cached_clip.generate(
            tokens,
            do_sample=True,
            max_length=actual_max_length,
            temperature=float(_cached_params.get('temperature', 0.7)),
            top_k=int(_cached_params.get('top_k', 64)),
            top_p=float(_cached_params.get('top_p', 0.95)),
            repetition_penalty=float(_cached_params.get('repetition_penalty', 1.05)),
            seed=actual_seed,
        )

        # Prevents VRAM corruption / hangs on later generations when prefetch graphs
        # are enabled (ComfyUI Issue #16441)
        try:
            if hasattr(comfy.model_prefetch, 'cleanup_prefetch_queues'):
                comfy.model_prefetch.cleanup_prefetch_queues()
                print("[iz_chat API] CUDA Graph cache cleaned up (fix for Issue #16441)")
        except Exception as cleanup_err:
            print(f"[iz_chat API] Cleanup warning: {cleanup_err}")

    except Exception as e:
        print(f"[iz_chat API] Generation error: {e}")
        import traceback
        traceback.print_exc()
        sys.stderr = old_stderr
        return None, None, f"Generation error: {str(e)}"
    finally:
        sys.stderr = old_stderr

    _progress['stage'] = 'decoding'
    _progress['elapsed'] = time.time() - start_time

    response_text = _cached_clip.decode(generated_ids).strip()

    elapsed = time.time() - start_time
    _progress['stage'] = 'done'
    _progress['elapsed'] = elapsed

    img_info = f", {image_tensor.shape[0]} img" if image_tensor is not None else ""
    print(f"[iz_chat API] Response ({len(response_text)} chars, {elapsed:.1f}s{img_info})")
    print(f"[iz_chat API] Response: {response_text[:500]}")

    return response_text, actual_seed, None

@routes.post('/iz_chat/generate')
async def generate(request):
    try:
        data = await request.json()
        system_prompt = data.get('system_prompt', 'You are a helpful assistant.')
        chat_history = data.get('chat_history', [])
        image_b64 = data.get('image_b64', None)
        max_image_mp = data.get('max_image_mp', None)
        max_length = data.get('max_length', None)
        seed = data.get('seed', None)

        print(f"[iz_chat API] === /generate ===")
        print(f"[iz_chat API] chat_history: {len(chat_history)} messages, image: {'yes' if image_b64 else 'no'}")

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            lambda: do_generate_sync(
                system_prompt, chat_history, image_b64,
                None, False, max_image_mp, max_length, seed
            )
        )

        response_text, actual_seed, error = result
        _finish_progress()

        if error:
            return web.json_response({'success': False, 'message': error})

        chat_history.append({"role": "assistant", "content": response_text})

        return web.json_response({
            'success': True,
            'response': response_text,
            'chat_history': chat_history,
            'seed': actual_seed,
        })

    except Exception as e:
        _finish_progress()
        import traceback
        traceback.print_exc()
        return web.json_response({'success': False, 'message': str(e)})

@routes.post('/iz_chat/regenerate')
async def regenerate(request):
    try:
        data = await request.json()
        system_prompt = data.get('system_prompt', 'You are a helpful assistant.')
        chat_history = data.get('chat_history', [])
        use_new_seed = data.get('use_new_seed', False)
        image_b64 = data.get('image_b64', None)
        max_image_mp = data.get('max_image_mp', None)
        max_length = data.get('max_length', None)
        seed = data.get('seed', None)

        print(f"[iz_chat API] === /regenerate === use_new_seed: {use_new_seed}")

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            lambda: do_generate_sync(
                system_prompt, chat_history, image_b64,
                None, use_new_seed, max_image_mp, max_length, seed
            )
        )

        response_text, actual_seed, error = result
        _finish_progress()

        if error:
            return web.json_response({'success': False, 'message': error})

        return web.json_response({
            'success': True,
            'response': response_text,
            'seed': actual_seed,
        })

    except Exception as e:
        _finish_progress()
        import traceback
        traceback.print_exc()
        return web.json_response({'success': False, 'message': str(e)})

@routes.get('/iz_chat/progress')
async def progress(request):
    return web.json_response(_progress)

@routes.get('/iz_chat/status')
async def status(request):
    return web.json_response({
        'model_loaded': _cached_clip is not None,
        'token_limit': _cached_params.get('token_limit', 4096),
        'is_generating': is_chat_generating(),
        'vram_mode': get_vram_mode(),
        'dev': dev,
    })

@routes.get('/iz_chat/workflow_status')
async def workflow_status(request):
    return web.json_response({
        'workflow_running': is_workflow_running(),
    })

@routes.get('/iz_chat/queue_status')
async def queue_status(request):
    """
    Checks prompt queue DIRECTLY on server.
    Detects ANY running workflow, not just those with iz_chat node.
    """
    try:
        prompt_queue = PromptServer.instance.prompt_queue

        running = 0
        pending = 0

        with prompt_queue.mutex:
            if hasattr(prompt_queue, 'currently_running'):
                running = len(prompt_queue.currently_running)
            if hasattr(prompt_queue, 'queue'):
                pending = len(prompt_queue.queue)

        active = running > 0 or pending > 0

        return web.json_response({
            'running': running,
            'pending': pending,
            'active': active,
        })
    except Exception as e:
        if dev:
            print(f"[iz_chat API] queue_status error: {e}")
        return web.json_response({
            'running': 0,
            'pending': 0,
            'active': False,
            'error': str(e),
        })
