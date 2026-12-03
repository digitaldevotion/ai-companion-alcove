#!/usr/bin/env python3
# ============================================
# Alcove — Configuration Setup Wizard (GUI)
# ============================================
# Tkinter-based version of utils/setup.py. Generates config.py from
# utils/config_template.py using the same substitution rules as the
# terminal wizard.

import os
import re
import sys
import shutil
import tkinter as tk
from datetime import datetime, timedelta
from tkinter import ttk, messagebox
from pathlib import Path


# ── Auto-activate ~/alcove-env (macOS / Linux / Windows) ────────────
if not os.environ.get("VIRTUAL_ENV") and sys.prefix == sys.base_prefix:
    _venv_dir = os.path.expanduser("~/alcove-env")
    if os.name == "nt":
        _venv_bin = os.path.join(_venv_dir, "Scripts")
        _venv_python = os.path.join(_venv_bin, "python.exe")
    else:
        _venv_bin = os.path.join(_venv_dir, "bin")
        _venv_python = os.path.join(_venv_bin, "python3")
    if os.path.isfile(_venv_python):
        os.environ["VIRTUAL_ENV"] = _venv_dir
        os.environ["PATH"] = _venv_bin + os.pathsep + os.environ.get("PATH", "")
        # GUI mode: relaunch inside the venv interpreter.
        if os.name == "nt":
            import subprocess
            completed = subprocess.run([_venv_python] + sys.argv)
            sys.exit(completed.returncode)
        os.execv(_venv_python, [_venv_python] + sys.argv)


def _detect_local_tz():
    try:
        local = datetime.now().astimezone()
        offset = local.utcoffset() or timedelta(0)
        total_min = int(offset.total_seconds()) // 60
        sign = "+" if total_min >= 0 else "-"
        absmin = abs(total_min)
        off_str = f"UTC{sign}{absmin // 60:02d}:{absmin % 60:02d}"
        name = local.tzname() or off_str
        return f"{name}, currently {off_str}"
    except Exception:
        return "this server"


class SetupWizard(tk.Tk):
    def __init__(self, template_path, config_path):
        super().__init__()
        self.title("Alcove Configuration Wizard")
        self.minsize(620, 680)
        self.template_path = template_path
        self.config_path = config_path

        self.template_content = template_path.read_text(encoding="utf-8")

        m = re.search(r'CURRENT_TEXT_MODEL\s*=\s*"([^"]*)"', self.template_content)
        self.tmpl_text_model = m.group(1) if m else "z-ai/glm-5.1"
        m = re.search(r'CURRENT_IMAGE_MODEL\s*=\s*"([^"]*)"', self.template_content)
        self.tmpl_image_model = m.group(1) if m else "google/gemini-3.1-flash-image-preview"
        m = re.search(r'CURRENT_VIDEO_MODEL\s*=\s*"([^"]*)"', self.template_content)
        self.tmpl_video_model = m.group(1) if m else "google/veo-3.1-lite"

        self._build_ui()
        self._on_provider_change()

    # ── UI helpers ──────────────────────────────────────────────
    def _section(self, parent, title):
        frame = ttk.LabelFrame(parent, text=title, padding=10)
        frame.pack(fill="x", padx=10, pady=5)
        return frame

    def _row(self, parent, label, default="", width=44, show=None, attr=None):
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=2)
        ttk.Label(frame, text=label).pack(anchor="w")
        var = tk.StringVar(value=default)
        entry = ttk.Entry(frame, textvariable=var, width=width, show=show)
        entry.pack(fill="x")
        if attr:
            setattr(self, attr, entry)
        return var

    def _build_ui(self):
        outer = ttk.Frame(self)
        outer.pack(fill="both", expand=True)

        canvas = tk.Canvas(outer, highlightthickness=0)
        vsb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        body = ttk.Frame(canvas, padding=(10, 10))
        canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        # Mouse-wheel scrolling (macOS/Windows + Linux)
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(-e.delta, "units"))
        canvas.bind_all("<Button-4>", lambda e: canvas.yview_scroll(-1, "units"))
        canvas.bind_all("<Button-5>", lambda e: canvas.yview_scroll(1, "units"))
        self._canvas = canvas

        ttk.Label(
            body,
            text="Alcove Configuration Wizard",
            font=("TkDefaultFont", 16, "bold"),
        ).pack(pady=(0, 2))
        ttk.Label(
            body,
            text="Fill in the fields below to generate your config.py.\n"
                 "Fields marked (optional) may be left blank.",
            justify="center",
        ).pack(pady=(0, 8))

        # 0. Timezone
        sec = self._section(body, "Timezone")
        tz_hint = _detect_local_tz()
        ttk.Label(
            sec,
            text=f"UTC offset in hours (e.g. -5, +1, 5.5). Leave blank to use this\n"
                 f"computer's local time zone ({tz_hint}).",
            justify="left",
        ).pack(anchor="w")
        self.timezone_offset = self._row(sec, "UTC offset (optional):")

        # 1. Discord token
        sec = self._section(body, "Discord")
        self.discord_token = self._row(
            sec, "Discord token (required):", show="•"
        )

        # 2/3. LLM keys + provider
        sec = self._section(body, "LLM Provider")
        ttk.Label(
            sec,
            text="Enter at least one API key. The default provider is chosen\n"
                 "from whichever keys you supply.",
            justify="left",
        ).pack(anchor="w")
        self.openrouter_key = self._row(sec, "OpenRouter key (optional):", show="•")
        self.nanogpt_key = self._row(sec, "NanoGPT key (optional):", show="•")
        self.provider = tk.StringVar(value="openrouter")
        prow = ttk.Frame(sec)
        prow.pack(fill="x", pady=(6, 0))
        ttk.Label(prow, text="Default provider:").pack(side="left")
        ttk.Radiobutton(prow, text="OpenRouter", value="openrouter",
                        variable=self.provider,
                        command=self._on_provider_change).pack(side="left", padx=8)
        ttk.Radiobutton(prow, text="NanoGPT", value="nanogpt",
                        variable=self.provider,
                        command=self._on_provider_change).pack(side="left")

        # Models
        sec = self._section(body, "Default Models")
        ttk.Label(
            sec,
            text="Browse models at:\n"
                 "  NanoGPT    — https://nano-gpt.com/models/text\n"
                 "  OpenRouter — https://openrouter.ai/models",
            justify="left",
        ).pack(anchor="w", pady=(0, 4))
        self.current_text_model = self._row(sec, "Text model:")
        self.current_image_model = self._row(sec, "Image model:")
        self.current_video_model = self._row(sec, "Video model:")

        # Voice mode
        sec = self._section(body, "Voice Mode")
        ttk.Label(
            sec,
            text="Voice mode lets your companion speak in voice channels and\n"
                 "transcribe your voice messages. Requires ffmpeg on your PATH.\n"
                 "See: https://ai-alcove.neocities.org/",
            justify="left",
        ).pack(anchor="w", pady=(0, 4))
        vrow = ttk.Frame(sec)
        vrow.pack(fill="x", pady=2)
        ttk.Label(vrow, text="Voice mode provider:").pack(side="left")
        self.voice_mode_provider = tk.StringVar(value="disable")
        self.voice_combo = ttk.Combobox(
            vrow, state="readonly", width=14, textvariable=self.voice_mode_provider
        )
        self.voice_combo.pack(side="left", padx=8)
        self.voice_combo.bind("<<ComboboxSelected>>", self._on_voice_change)

        self.elevenlabs_api_key = self._row(
            sec, "ElevenLabs API key (required for ElevenLabs voice):",
            show="•", attr="elevenlabs_api_key_widget",
        )
        self.voice_id = self._row(
            sec, "Voice ID / voice name (e.g. george):",
            attr="voice_id_widget",
        )
        self.voice_tts_model = self._row(
            sec, "Voice TTS model:", attr="voice_tts_model_widget",
        )
        self.voice_transcription_model = self._row(
            sec, "Voice transcription model:",
            attr="voice_transcription_model_widget",
        )
        self.current_voice_text_model = self._row(
            sec, "Voice text model (used to generate voice replies):",
            attr="current_voice_text_model_widget",
        )
        self.live_voice_send_phrase = self._row(
            sec,
            'Live Voice send phrase (optional, must be multi-word,\n'
            'e.g. "please send"):',
            attr="live_voice_send_phrase_widget",
        )

        # Buttons
        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=12)
        ttk.Button(btns, text="Generate config.py",
                   command=self._generate).pack(side="right")
        ttk.Button(btns, text="Quit",
                   command=self.destroy).pack(side="right", padx=8)

    # ── Dynamic behavior ────────────────────────────────────────
    def _on_provider_change(self, event=None):
        provider = self.provider.get()
        if provider == "openrouter":
            default_text = self.tmpl_text_model
            default_image = self.tmpl_image_model
            default_video = self.tmpl_video_model
        else:
            if self.tmpl_text_model.startswith("z-ai/"):
                default_text = "zai-org/" + self.tmpl_text_model[len("z-ai/"):]
            else:
                default_text = self.tmpl_text_model
            default_image = "nano-banana-2"
            default_video = "google/gemini-omni-flash/v1.2"
        self.current_text_model.set(default_text)
        self.current_image_model.set(default_image)
        self.current_video_model.set(default_video)

        if provider == "openrouter":
            self.voice_combo["values"] = ["openrouter", "elevenlabs", "disable"]
        else:
            self.voice_combo["values"] = ["elevenlabs", "disable"]
        if (self.voice_mode_provider.get() == "openrouter"
                and provider != "openrouter"):
            self.voice_mode_provider.set("disable")
        self._on_voice_change()

    def _on_voice_change(self, event=None):
        vmp = self.voice_mode_provider.get().strip().lower()
        if vmp in ("disable", "disabled", "none", "off", ""):
            vmp = ""

        eleven = vmp == "elevenlabs"
        openrouter = vmp == "openrouter"
        enable_voice = eleven or openrouter

        if eleven:
            if not self.voice_tts_model.get().strip():
                self.voice_tts_model.set("eleven_v4_turbo")
            if not self.voice_transcription_model.get().strip():
                self.voice_transcription_model.set("scribe_v2")
        elif openrouter:
            self.elevenlabs_api_key.set("")
            if not self.voice_id.get().strip():
                self.voice_id.set("george")
            if not self.voice_tts_model.get().strip():
                self.voice_tts_model.set("elevenlabs/eleven-v4-turbo")
            if not self.voice_transcription_model.get().strip():
                self.voice_transcription_model.set("elevenlabs/scribe-v2")
        else:
            self.elevenlabs_api_key.set("")
            self.voice_id.set("")
            self.voice_tts_model.set("")
            self.voice_transcription_model.set("")

        self.elevenlabs_api_key_widget.state(
            ["!disabled"] if eleven else ["disabled"]
        )
        for w in (
            self.voice_id_widget,
            self.voice_tts_model_widget,
            self.voice_transcription_model_widget,
            self.current_voice_text_model_widget,
            self.live_voice_send_phrase_widget,
        ):
            w.state(["!disabled"] if enable_voice else ["disabled"])
        if enable_voice:
            self.current_voice_text_model.set(self.current_text_model.get())

    # ── Validation + generation ──────────────────────────────────
    def _collect(self):
        vmp = self.voice_mode_provider.get().strip().lower()
        if vmp in ("disable", "disabled", "none", "off", ""):
            vmp = ""
        vals = {
            "timezone_offset": self.timezone_offset.get().strip(),
            "discord_token": self.discord_token.get().strip(),
            "openrouter_key": self.openrouter_key.get().strip(),
            "nanogpt_key": self.nanogpt_key.get().strip(),
            "provider": self.provider.get(),
            "text_model": self.current_text_model.get().strip(),
            "image_model": self.current_image_model.get().strip(),
            "video_model": self.current_video_model.get().strip(),
            "voice_mode_provider": vmp,
            "elevenlabs_api_key": self.elevenlabs_api_key.get().strip(),
            "voice_id": self.voice_id.get().strip(),
            "voice_tts_model": self.voice_tts_model.get().strip(),
            "voice_transcription_model": self.voice_transcription_model.get().strip(),
            "voice_text_model": self.current_voice_text_model.get().strip(),
            "live_voice_send_phrase": self.live_voice_send_phrase.get().strip(),
        }

        # Validation (mirrors the CLI wizard rules)
        if not vals["discord_token"]:
            raise ValueError("Discord token is required.")
        if not vals["openrouter_key"] and not vals["nanogpt_key"]:
            raise ValueError(
                "You must enter at least one API key (OpenRouter or NanoGPT)."
            )
        if vals["provider"] == "openrouter" and not vals["openrouter_key"]:
            raise ValueError(
                "Default provider is OpenRouter but no OpenRouter key was entered."
            )
        if vals["provider"] == "nanogpt" and not vals["nanogpt_key"]:
            raise ValueError(
                "Default provider is NanoGPT but no NanoGPT key was entered."
            )
        if not vals["text_model"]:
            raise ValueError("A text model is required.")

        if vals["timezone_offset"]:
            try:
                tz = float(vals["timezone_offset"])
                if not (-12 <= tz <= 14):
                    raise ValueError
            except ValueError:
                raise ValueError(
                    "UTC offset must be a number between -12 and +14 (e.g. -5, 5.5)."
                )

        if vmp == "openrouter" and vals["provider"] != "openrouter":
            raise ValueError(
                "OpenRouter voice mode requires an OpenRouter key / OpenRouter as provider."
            )
        if vmp == "elevenlabs":
            if not vals["elevenlabs_api_key"]:
                raise ValueError(
                    "ElevenLabs API key is required for ElevenLabs voice mode."
                )
            if not vals["voice_id"]:
                raise ValueError("Voice ID is required for ElevenLabs voice mode.")
        if vmp == "openrouter" and not vals["voice_id"]:
            vals["voice_id"] = "george"

        if vmp:
            if not vals["voice_tts_model"]:
                vals["voice_tts_model"] = (
                    "eleven_v4_turbo" if vmp == "elevenlabs"
                    else "elevenlabs/eleven-v4-turbo"
                )
            if not vals["voice_transcription_model"]:
                vals["voice_transcription_model"] = (
                    "scribe_v2" if vmp == "elevenlabs" else "elevenlabs/scribe-v2"
                )
            if not vals["voice_text_model"]:
                vals["voice_text_model"] = vals["text_model"]
        else:
            vals["voice_text_model"] = vals["text_model"]

        if vals["live_voice_send_phrase"] and not re.search(
            r"\s", vals["live_voice_send_phrase"]
        ):
            raise ValueError(
                "Live Voice send phrase must be multiple words "
                "(single-word phrases cause false triggers)."
            )
        return vals

    def _summary_text(self, v):
        if v["timezone_offset"]:
            sign = "" if v["timezone_offset"].startswith("-") else "+"
            tz_line = f"{'Timezone':<22}: UTC{sign}{v['timezone_offset']}"
        else:
            tz_line = f"{'Timezone':<22}: local (server time)"
        lines = [
            tz_line,
            f"{'Discord Token':<22}: {v['discord_token']}",
            f"{'OpenRouter Key':<22}: {v['openrouter_key'] or '(empty)'}",
            f"{'NanoGPT Key':<22}: {v['nanogpt_key'] or '(empty)'}",
            f"{'Default Provider':<22}: {v['provider']}",
            f"{'Text Model':<22}: {v['text_model']}",
            f"{'Image Model':<22}: {v['image_model']}",
            f"{'Video Model':<22}: {v['video_model']}",
            f"{'Voice Provider':<22}: {v['voice_mode_provider'] or '(disabled)'}",
        ]
        if v["voice_mode_provider"]:
            if v["voice_mode_provider"] == "elevenlabs":
                lines.append(
                    f"{'ElevenLabs API Key':<22}: {v['elevenlabs_api_key']}"
                )
            lines.append(f"{'Voice':<22}: {v['voice_id']}")
            lines.append(f"{'Voice TTS Model':<22}: {v['voice_tts_model']}")
            lines.append(
                f"{'Transcription Model':<22}: {v['voice_transcription_model']}"
            )
            lines.append(f"{'Voice Text Model':<22}: {v['voice_text_model']}")
            phrase = v["live_voice_send_phrase"] or "(not set)"
            lines.append(f"{'Live Voice Phrase':<22}: {phrase}")
        return "\n".join(lines)

    def _apply_template(self, v):
        content = self.template_content

        content = re.sub(
            r'(PROVIDER\s*=\s*os\.getenv\("PROVIDER",\s*")[^"]*("\))',
            rf'\g<1>{v["provider"]}\g<2>', content,
        )
        content = content.replace("REPLACE_WITH_DISCORD_TOKEN", v["discord_token"])
        content = content.replace("REPLACE_WITH_OPENROUTER_KEY", v["openrouter_key"])
        content = re.sub(
            r'(NANOGPT_KEY\s*=\s*os\.getenv\("NANOGPT_KEY",\s*")[^"]*("\))',
            rf'\g<1>{v["nanogpt_key"]}\g<2>', content,
        )
        content = content.replace(
            "REPLACE_WITH_ELEVENLABS_API_KEY", v["elevenlabs_api_key"]
        )
        content = content.replace("REPLACE_WITH_VOICE_ID", v["voice_id"])
        content = re.sub(
            r'(?m)^(VOICE_MODE_PROVIDER\s*=\s*")[^"]*(")',
            rf'\g<1>{v["voice_mode_provider"]}\g<2>', content,
        )
        if v["voice_tts_model"]:
            content = re.sub(
                r'(?m)^(VOICE_TTS_MODEL\s*=\s*")[^"]*(")',
                rf'\g<1>{v["voice_tts_model"]}\g<2>', content,
            )
        if v["voice_transcription_model"]:
            content = re.sub(
                r'(?m)^(VOICE_TRANSCRIPTION_MODEL\s*=\s*")[^"]*(")',
                rf'\g<1>{v["voice_transcription_model"]}\g<2>', content,
            )
        content = content.replace(
            'LIVE_VOICE_SEND_PHRASE = ""',
            f'LIVE_VOICE_SEND_PHRASE = "{v["live_voice_send_phrase"]}"',
        )
        content = re.sub(
            r'(?<![A-Za-z_])(CURRENT_TEXT_MODEL\s*=\s*")[^"]*(")',
            rf'\g<1>{v["text_model"]}\g<2>', content,
        )
        content = re.sub(
            r'(CURRENT_IMAGE_MODEL\s*=\s*")[^"]*(")',
            rf'\g<1>{v["image_model"]}\g<2>', content,
        )
        content = re.sub(
            r'(CURRENT_VIDEO_MODEL\s*=\s*")[^"]*(")',
            rf'\g<1>{v["video_model"]}\g<2>', content,
        )
        content = re.sub(
            r'(VOICE_CURRENT_TEXT_MODEL\s*=\s*")[^"]*(")',
            rf'\g<1>{v["voice_text_model"]}\g<2>', content,
        )
        tz_value = '"local"' if not v["timezone_offset"] else v["timezone_offset"]
        content = re.sub(
            r'(TIMEZONE_OFFSET\s*=\s*)[^\s#]+',
            rf'\g<1>{tz_value}', content,
        )
        return content

    def _generate(self):
        try:
            v = self._collect()
        except ValueError as e:
            messagebox.showerror("Validation Error", str(e), parent=self)
            return

        # Confirmation with summary
        if not messagebox.askyesno(
            "Confirm Configuration",
            "Is everything correct?\n\n" + self._summary_text(v),
            parent=self,
        ):
            return

        root_dir = self.config_path.parent

        # Overwrite handling + backup
        if self.config_path.exists():
            backup_path = root_dir / (
                "config.py_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            )
            backup_note = ""
            try:
                shutil.copy2(self.config_path, backup_path)
                backup_note = f"\n\nA backup will be created: {backup_path.name}"
            except Exception as e:
                if not messagebox.askyesno(
                    "Warning",
                    f"config.py already exists and creating a backup failed ({e}).\n"
                    "Overwrite anyway?",
                    parent=self,
                ):
                    return
            if not messagebox.askyesno(
                "Overwrite?",
                f"config.py already exists at:\n{self.config_path}\n\n"
                f"Do you wish to overwrite it?{backup_note}",
                parent=self,
            ):
                return

        try:
            content = self._apply_template(v)
            with open(self.config_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as e:
            messagebox.showerror(
                "Error", f"Error writing config.py: {e}", parent=self
            )
            return

        msg = (f"Success! config.py has been generated.\n\n"
               f"File created at: {self.config_path}")
        if v["voice_mode_provider"] and not shutil.which("ffmpeg"):
            msg += ("\n\nWarning: Voice mode is configured but ffmpeg was not "
                    "found on PATH.\nVoice mode will not work until ffmpeg is "
                    "installed.\nSee: https://ai-alcove.neocities.org/")
        messagebox.showinfo("Success", msg, parent=self)
        self.destroy()


def main():
    utils_dir = Path(__file__).parent.resolve()
    root_dir = utils_dir.parent.resolve()
    template_path = utils_dir / "config_template.py"
    config_path = root_dir / "config.py"

    if not template_path.exists():
        print(f"Error: Config template not found at: {template_path}")
        return 1

    try:
        app = SetupWizard(template_path, config_path)
        app.mainloop()
    except tk.TclError as e:
        print(f"Error: Could not start GUI ({e}).")
        print("Run this on a system with a display, or use utils/setup.py instead.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())