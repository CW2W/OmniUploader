"""
OmniUploader — Chat Tab (PySide6)
Interactive chat interface with selected LLM provider for content generation tasks.
Features streaming responses, conversation history, model switching.
"""
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLineEdit, QPushButton,
    QTextEdit, QLabel, QComboBox, QMessageBox, QSplitter, QFrame
)
from PySide6.QtCore import Qt, QThread, Signal

try:
    from core.chat_client import ChatClient
except ImportError as e:
    print(f"[chat_tab] Warning: {e}")


class StreamWorker(QThread):
    """Background worker that streams LLM response and emits chunks."""
    
    chunk_received = Signal(str)
    finished_streaming = Signal(str, str)  # full_text, model
    
    def __init__(self, client, message, model=None, system_prompt=None):
        super().__init__()
        self.client = client
        self.message = message
        self.model = model
        self.system_prompt = system_prompt
    
    def run(self):
        try:
            chunks = []
            full_text = ""
            
            for chunk in self.client.stream_message(
                self.message, 
                model=self.model,
                system_prompt=self.system_prompt
            ):
                chunks.append(chunk)
                full_text += chunk
                self.chunk_received.emit(chunk)
            
            self.finished_streaming.emit(full_text, self.model or "unknown")
        except Exception as e:
            self.finished_streaming.emit(f"[Ошибка]: {e}", "error")


class ChatTab(QWidget):
    """Chat interface tab for OmniUploader."""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        
        # Initialize client from config
        try:
            self.client = ChatClient.from_config()
            self.models = []
            self.refresh_models()
        except Exception as e:
            print(f"[chat_tab] Failed to init client: {e}")
            self.client = None
            self.models = []
        
        # Conversation history
        self.conversation_history = []
        
        layout = QVBoxLayout()
        
        # Top bar: model selector + refresh button
        top_bar = QHBoxLayout()
        
        model_label = QLabel("Модель:")
        top_bar.addWidget(model_label)
        
        self.model_combo = QComboBox()
        top_bar.addWidget(self.model_combo, stretch=1)
        
        refresh_btn = QPushButton("Обновить")
        refresh_btn.clicked.connect(self.refresh_models)
        top_bar.addWidget(refresh_btn)
        
        clear_btn = QPushButton("Очистить чат")
        clear_btn.clicked.connect(self.clear_chat)
        top_bar.addWidget(clear_btn)
        
        layout.addLayout(top_bar)
        
        # Splitter: chat history on left, input on right (or bottom)
        splitter = QSplitter(Qt.Vertical)
        
        # Chat display area
        self.chat_display = QTextEdit()
        self.chat_display.setReadOnly(True)
        self.chat_display.setFontFamily("Consolas")
        self.chat_display.setPlaceholderText("История чата появится здесь...")
        splitter.addWidget(self.chat_display)
        
        # Input area
        input_frame = QFrame()
        input_layout = QVBoxLayout(input_frame)
        
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("Введите запрос для генерации контента...")
        self.input_edit.returnPressed.connect(self.send_message)
        input_layout.addWidget(self.input_edit)
        
        # Send button + status label
        btn_row = QHBoxLayout()
        
        self.send_btn = QPushButton("Отправить ▶")
        self.send_btn.clicked.connect(self.send_message)
        btn_row.addWidget(self.send_btn, stretch=1)
        
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: gray; font-style: italic;")
        btn_row.addWidget(self.status_label)
        
        input_layout.addLayout(btn_row)
        
        splitter.addWidget(input_frame)
        splitter.setSizes([400, 150])
        
        layout.addWidget(splitter)
    
    def refresh_models(self):
        """Refresh the list of available models from the provider."""
        try:
            if self.client is None:
                return
            
            print("[chat_tab] Refreshing model list...")
            self.models = self.client.list_models()
            
            # Clear and repopulate combo box
            current_text = self.model_combo.currentText() if self.model_combo.count() > 0 else ""
            self.model_combo.clear()
            self.model_combo.addItems(self.models)
            
            # Try to restore previous selection, or select default
            if current_text in self.models:
                self.model_combo.setCurrentIndex(self.models.index(current_text))
            elif self.client.default_model and self.client.default_model in self.models:
                self.model_combo.setCurrentIndex(self.models.index(self.client.default_model))
            elif len(self.models) > 0:
                # Select first non-whisper model (whisper models are for ASR, not chat)
                for i, m in enumerate(self.models):
                    if "whisper" not in m.lower():
                        self.model_combo.setCurrentIndex(i)
                        break
            
            print(f"[chat_tab] Loaded {len(self.models)} models")
        except Exception as e:
            print(f"[chat_tab] Error refreshing models: {e}")
            QMessageBox.warning(self, "Ошибка", f"Не удалось обновить список моделей:\n{e}")
    
    def send_message(self):
        """Send the user's message and display the response."""
        message = self.input_edit.text().strip()
        if not message:
            return
        
        model_name = self.model_combo.currentText() or None
        
        # Add user message to history
        self.conversation_history.append({"role": "user", "content": message})
        
        # Display user message in chat
        self.chat_display.append(f"[Вы]: {message}")
        self.input_edit.clear()
        
        # Start streaming response
        self.status_label.setText("Получаю ответ...")
        self.send_btn.setEnabled(False)
        
        worker = StreamWorker(
            client=self.client,
            message=message,
            model=model_name,
            system_prompt=None  # Could add custom system prompt later
        )
        worker.chunk_received.connect(self._on_chunk)
        worker.finished_streaming.connect(lambda full, m: self._on_finished(full, m))
        worker.start()
    
    def _on_chunk(self, chunk):
        """Handle incoming response chunks."""
        # Append to chat display (need to update last line, not add new one for streaming)
        cursor = self.chat_display.textCursor()
        cursor.movePosition(cursor.End)
        cursor.insertText(chunk)
        self.chat_display.setTextCursor(cursor)
        
        # Auto-scroll
        scrollbar = self.chat_display.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())
    
    def _on_finished(self, full_text, model_name):
        """Handle streaming completion."""
        # Add assistant message to history (with full text for context)
        self.conversation_history.append({"role": "assistant", "content": full_text})
        
        # Add divider after the response
        cursor = self.chat_display.textCursor()
        cursor.movePosition(cursor.End)
        cursor.insertBlock()
        cursor.insertText("---")
        cursor.insertBlock()
        
        self.status_label.setText("")
        self.send_btn.setEnabled(True)
    
    def clear_chat(self):
        """Clear the chat history."""
        if QMessageBox.question(
            self, "Очистить чат", 
            "Удалить всю историю разговора?",
            QMessageBox.Yes | QMessageBox.No
        ) == QMessageBox.Yes:
            self.conversation_history = []
            self.chat_display.clear()
