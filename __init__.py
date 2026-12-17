import time
from datetime import datetime

TIME_FMT = "%Y%m%d %H:%M:%S"  # yyyymmdd hh24:mi:ss


class AnyType(str):
    def __ne__(self, other):
        return False


ANY = AnyType("*")

# 每次运行的记录：工作流开始时间、各节点结束时间(毫秒)
_state = {"start_ms": None, "finish": {}}


def _install_hooks():
    try:
        import execution

        # 1) 工作流开始：清空记录
        PE = execution.PromptExecutor
        if not getattr(PE, "_time_tools_hooked", False):
            orig_msg = PE.add_message

            # 按原方法签名定位 event 参数，兼容 (event, data, broadcast) 与
            # (run, event, data, broadcast) 两种版本
            try:
                import inspect
                params = [
                    p.name for p in inspect.signature(orig_msg).parameters.values()
                    if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                ]
                if params and params[0] == "self":
                    params = params[1:]
                event_index = params.index("event") if "event" in params else None
            except Exception:
                event_index = None

            def wrapped_msg(self, *args, **kwargs):
                event = kwargs.get("event")
                if event is None:
                    if event_index is not None and len(args) > event_index:
                        event = args[event_index]
                    else:
                        # 原方法被别的插件包装过、签名丢失时，按位置兜底
                        event = args[1] if len(args) >= 2 and isinstance(args[1], str) else None
                        if event is None and args:
                            event = args[0]
                if event == "execution_start":
                    _state["start_ms"] = time.time() * 1000
                    _state["finish"] = {}
                return orig_msg(self, *args, **kwargs)

            PE.add_message = wrapped_msg
            PE._time_tools_hooked = True

        # 2) 每个节点执行完：记录结束时间
        if not getattr(execution, "_time_tools_exec_hooked", False):
            orig_exec = execution.execute

            async def wrapped_exec(*args, **kwargs):
                result = await orig_exec(*args, **kwargs)
                try:
                    item = kwargs.get("current_item", args[3] if len(args) > 3 else None)
                    if item is not None:
                        _state["finish"][str(item)] = time.time() * 1000
                except Exception:
                    pass
                return result

            execution.execute = wrapped_exec
            execution._time_tools_exec_hooked = True
    except Exception as e:
        print(f"[time_tools] 挂接失败，节点将退化为使用自身执行时刻: {e}")


_install_hooks()


def fmt_ms(ms):
    return datetime.fromtimestamp(ms / 1000).strftime(TIME_FMT)


def upstream_finish_ms(prompt, unique_id, input_name):
    """查 input_name 连接的上游节点的结束时间；查不到返回 None"""
    try:
        link = prompt[str(unique_id)]["inputs"].get(input_name)
        if isinstance(link, list) and len(link) == 2:
            return _state["finish"].get(str(link[0]))
    except Exception:
        pass
    return None


# ---------- 节点1：当前时间 ----------
class CurrentTimeNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {}, "optional": {"any_input": (ANY,)}}

    RETURN_TYPES = ("STRING", "INT", ANY)
    RETURN_NAMES = ("time", "timestamp_ms", "any_output")
    FUNCTION = "run"
    CATEGORY = "utils-leo/time"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def run(self, any_input=None):
        now = time.time() * 1000
        return (fmt_ms(now), int(now), any_input)


# ---------- 节点2：耗时 ----------
class ElapsedTimeNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {"input_1": (ANY,), "input_2": (ANY,)},
            "hidden": {"prompt": "PROMPT", "unique_id": "UNIQUE_ID"},
        }

    RETURN_TYPES = ("INT", "INT", "STRING", "STRING")
    RETURN_NAMES = ("elapsed_ms", "elapsed_sec", "time_1", "time_2")
    FUNCTION = "run"
    CATEGORY = "utils-leo/time"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def run(self, input_1=None, input_2=None, prompt=None, unique_id=None):
        now = time.time() * 1000
        has1 = input_1 is not None
        has2 = input_2 is not None

        if has1 and has2:
            start = upstream_finish_ms(prompt, unique_id, "input_1")
            end = upstream_finish_ms(prompt, unique_id, "input_2")
            if start is None or end is None:
                print("[time_tools] 某个上游节点本次没有执行(可能被缓存)，缺失的时间用当前时刻代替")
            start = start if start is not None else now
            end = end if end is not None else now
        else:
            name = "input_1" if has1 else ("input_2" if has2 else None)
            end = upstream_finish_ms(prompt, unique_id, name) if name else None
            if name and end is None:
                print("[time_tools] 上游节点本次没有执行(可能被缓存)，结束时间用当前时刻代替")
            end = end if end is not None else now
            start = _state["start_ms"] or end

        return (int(round(end - start)), int(round(end - start)/1000), fmt_ms(start), fmt_ms(end))


# ---------- 节点3：获取视频信息 ----------
class VideoInfoNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"video": ("VIDEO",)}}

    RETURN_TYPES = ("IMAGE", "AUDIO", "FLOAT", "COMBO", "COMBO", "FLOAT", "INT")
    RETURN_NAMES = (
        "images", "audio", "fps", "bit_depth", "color_space", "duration", "images_count",
    )
    FUNCTION = "run"
    CATEGORY = "utils-leo/video"

    def run(self, video):
        components = video.get_components()
        images = components.images
        audio = components.audio
        fps = float(components.frame_rate) if components.frame_rate else 0.0

        try:
            bit_depth = video.get_bit_depth()
        except Exception:
            bit_depth = 8
        try:
            color_space = video.get_color_space()
        except Exception:
            color_space = "sRGB"

        # 优先用视频自身的时长；没有时用「帧数 / 帧率」兜底
        duration = None
        try:
            duration = float(video.get_duration())
        except Exception:
            pass
        if not duration or duration <= 0:
            try:
                duration = images.shape[0] / fps if fps else 0.0
            except Exception:
                duration = 0.0

        try:
            images_count = int(images.shape[0])
        except Exception:
            images_count = 0

        return (images, audio, fps, bit_depth, color_space, float(duration), images_count)


NODE_CLASS_MAPPINGS = {
    "Leo_CurrentTimeNode": CurrentTimeNode,
    "Leo_ElapsedTimeNode": ElapsedTimeNode,
    "Leo_VideoInfoNode": VideoInfoNode,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "Leo_CurrentTimeNode": "当前时间 (yyyymmdd hh24:mi:ss)",
    "Leo_ElapsedTimeNode": "耗时计算 (ms)",
    "Leo_VideoInfoNode": "获取视频信息",
}