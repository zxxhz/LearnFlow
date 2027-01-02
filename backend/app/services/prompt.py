"""Prompt 模板加载与渲染（保留原调用入口，实现由共享包 learnflow_core 提供）。"""
from learnflow_core.prompt import load_prompt, preload_prompts, prompt_names, render_prompt

__all__ = ["load_prompt", "preload_prompts", "prompt_names", "render_prompt"]
