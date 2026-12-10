"""
OmniUploader — LLM Chat Client (provider-agnostic)
Same interface as CutterStudio's chat_client for cross-app consistency.
Uses OpenAI-compatible API to support LM Studio, OpenAI, Gemini, DeepSeek.

Usage:
    from core.chat_client import ChatClient
    client = ChatClient.from_config()  # Uses configs/default_config.json
    response = client.send_message("Generate title and description")
"""
import json
from pathlib import Path
from typing import Optional, List, Dict, Any, Generator

try:
    from openai import OpenAI
except ImportError:
    raise ImportError("openai package required. Install with: pip install openai")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ChatClient:
    """Provider-agnostic chat client using OpenAI-compatible API."""
    
    def __init__(self, base_url: str, api_key: Optional[str] = None, default_model: Optional[str] = None):
        self.base_url = base_url
        self.api_key = api_key or "lm-studio"
        self.default_model = default_model
        self.client = OpenAI(base_url=base_url, api_key=self.api_key)
    
    @classmethod
    def from_config(cls, config_path: Optional[str] = None) -> "ChatClient":
        """Create client from project config file."""
        if config_path is None:
            config_path = PROJECT_ROOT / "configs" / "default_config.json"
        
        with open(config_path, encoding="utf-8") as f:
            cfg = json.load(f)
        
        llm_cfg = cfg.get("llm_director", {}) or {}
        return cls(
            base_url=llm_cfg.get("api_base", "http://localhost:1234/v1"),
            api_key=llm_cfg.get("api_key", "lm-studio"),
            default_model=llm_cfg.get("model")
        )
    
    def send_message(self, message: str, model: Optional[str] = None, 
                     system_prompt: Optional[str] = None, history: Optional[List[Dict]] = None) -> Dict:
        """Send a single message and get response."""
        messages = []
        
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        
        if history:
            messages.extend(history)
        
        messages.append({"role": "user", "content": message})
        
        model_name = model or self.default_model or "gpt-4o-mini"
        
        response = self.client.chat.completions.create(
            model=model_name,
            messages=messages
        )
        
        return {
            "model": model_name,
            "content": response.choices[0].message.content,
            "role": "assistant",
            "usage": response.usage.__dict__ if response.usage else None
        }
    
    def stream_message(self, message: str, model: Optional[str] = None,
                       system_prompt: Optional[str] = None) -> Generator[str, None, None]:
        """Stream a chat response (yields tokens as they arrive)."""
        messages = []
        
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        
        messages.append({"role": "user", "content": message})
        
        model_name = model or self.default_model or "gpt-4o-mini"
        
        response = self.client.chat.completions.create(
            model=model_name,
            messages=messages,
            stream=True
        )
        
        for chunk in response:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content
    
    def list_models(self) -> List[str]:
        """List available models on the current provider."""
        try:
            models = self.client.models.list()
            return [m.id for m in models.data]
        except Exception as e:
            print(f"[chat_client] Failed to list models: {e}")
            return []


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="OmniUploader Chat Client")
    parser.add_argument("--config", help="Path to config file")
    parser.add_argument("--model", help="Override model name")
    parser.add_argument("--list-models", action="store_true", help="List available models")
    parser.add_argument("message", nargs="?", default="Hello, test connection.")
    
    args = parser.parse_args()
    
    client = ChatClient.from_config(args.config)
    
    if args.list_models:
        print("Available models:")
        for m in client.list_models():
            print(f"  - {m}")
    else:
        response = client.send_message(args.message, model=args.model)
        print(f"[{response['model']}]: {response['content']}")
