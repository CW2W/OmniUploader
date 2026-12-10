"""
OmniUploader — Settings Tab (PySide6)
Tab widget containing LLM provider configuration and proxy management.
"""
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLineEdit, QLabel,
    QPushButton, QComboBox, QMessageBox, QTabWidget, QGroupBox,
    QCheckBox, QSplitter
)

# Управление прокси живёт в profiles_core.proxy_router (ProxyRouter:
# пул прокси + жёсткие привязки профиль→прокси, см. profiles_core/proxy_router.py
# и 01_CutterStudio/configs/proxies.json). Отдельный ProxySettingsManager не
# нужен — импорт из core.network_settings убран как мёртвый.


class LLMConfigForm(QWidget):
    """LLM provider configuration form."""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        
        layout = QFormLayout()
        
        # Provider selection
        self.provider_combo = QComboBox()
        self.provider_combo.addItems([
            "LM Studio (local)",
            "OpenAI API",
            "Google Gemini API",
            "DeepSeek API"
        ])
        layout.addRow("Провайдер:", self.provider_combo)
        
        # API URL
        self.api_url_edit = QLineEdit()
        layout.addRow("API URL:", self.api_url_edit)
        
        # Model name
        self.model_name_edit = QLineEdit()
        layout.addRow("Название модели:", self.model_name_edit)
        
        # API Key
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setText("lm-studio")  # Default for local LM Studio
        layout.addRow("API ключ:", self.api_key_edit)
        
        # Test connection button
        test_btn = QPushButton("Тест подключения")
        test_btn.clicked.connect(self._test_connection)
        layout.addRow(test_btn)
        
        # Status label
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: gray; font-style: italic;")
        layout.addRow(self.status_label)
    
    def _test_connection(self):
        """Test the connection to the LLM provider."""
        try:
            from core.chat_client import ChatClient
            
            api_url = self.api_url_edit.text().strip() or "http://localhost:1234/v1"
            api_key = self.api_key_edit.text().strip() or "lm-studio"
            
            print(f"[settings] Testing connection to {api_url}...")
            
            client = ChatClient(base_url=api_url, api_key=api_key)
            models = client.list_models()
            
            if len(models) > 0:
                self.status_label.setText(f"[OK] Подключение успешно! Найдено моделей: {len(models)}")
                self.status_label.setStyleSheet("color: green; font-weight: bold;")
                
                # Auto-fill model name with first non-whisper model
                for m in models:
                    if "whisper" not in m.lower():
                        self.model_name_edit.setText(m)
                        break
            
            else:
                self.status_label.setText("[FAIL] Подключение успешно, но моделей нет")
                self.status_label.setStyleSheet("color: orange;")
                
        except Exception as e:
            print(f"[settings] Connection test failed: {e}")
            self.status_label.setText(f"[FAIL] Ошибка подключения: {str(e)[:100]}")
            self.status_label.setStyleSheet("color: red;")


class SettingsTab(QTabWidget):
    """Settings tab with sub-tabs for different configuration sections."""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        
        # Sub-tab 1: LLM Provider Configuration
        self.llm_tab = QWidget()
        llm_layout = QVBoxLayout(self.llm_tab)
        
        info_label = QLabel(
            "Настройка подключения к LLM-провайдеру.\n"
            "Поддерживаются OpenAI-compatible API (LM Studio, OpenAI, Gemini, DeepSeek)."
        )
        info_label.setWordWrap(True)
        llm_layout.addWidget(info_label)
        
        self.llm_form = LLMConfigForm()
        llm_layout.addWidget(self.llm_form)
        
        # Save button for LLM settings
        save_llm_btn = QPushButton("Сохранить настройки LLM")
        save_llm_btn.clicked.connect(self._save_llm_settings)
        llm_layout.addWidget(save_llm_btn, alignment="right")
        
        self.addTab(self.llm_tab, "LLM Провайдер")
    
    def _save_llm_settings(self):
        """Save LLM settings to config file."""
        try:
            import json
            from pathlib import Path
            
            # Determine config path relative to executable/script location
            if hasattr(Path(__file__), 'resolve'):
                base_dir = Path(__file__).resolve().parent.parent
            else:
                base_dir = Path(".")
            
            config_path = base_dir / "configs" / "default_config.json"
            
            # Load existing config or create new one
            if config_path.exists():
                with open(config_path, encoding="utf-8") as f:
                    cfg = json.load(f)
            else:
                cfg = {}
            
            # Update LLM settings
            provider_idx = self.llm_form.provider_combo.currentIndex()
            
            api_url = self.llm_form.api_url_edit.text().strip() or "http://localhost:1234/v1"
            model_name = self.llm_form.model_name_edit.text().strip()
            api_key = self.llm_form.api_key_edit.text().strip()
            
            # Map provider index to URL if user didn't override
            if provider_idx == 0 and not api_url.startswith("http"):
                api_url = "http://localhost:1234/v1"
            elif provider_idx == 1:
                api_url = "https://api.openai.com/v1"
            # Gemini/DeepSeek use same OpenAI-compatible endpoint pattern
            
            cfg["llm_director"] = {
                "api_base": api_url,
                "model": model_name,
                "api_key": api_key,
                "provider": self.llm_form.provider_combo.currentText()
            }
            
            # Save to file
            with open(config_path, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
            
            QMessageBox.information(
                self, "Сохранено", 
                f"Настройки LLM сохранены в:\n{config_path}"
            )
            
        except Exception as e:
            print(f"[settings] Error saving LLM settings: {e}")
            QMessageBox.warning(self, "Ошибка", f"Не удалось сохранить настройки:\n{str(e)}")
