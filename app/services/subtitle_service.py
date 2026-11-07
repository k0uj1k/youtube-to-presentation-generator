from app.services.task_manager import TaskCancelledException
import json
import re
import subprocess
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import List, Dict, Optional
import yt_dlp


class SubtitleFetcher:
    """YouTube 用の字幕を取得するクラス。
    yt-dlp で安全なオリジナル字幕 URL を特定してダウンロード・パースする。
    YouTubeの429エラーを誘発する自動翻訳(tlang)を完全に回避する。
    """

    def __init__(self, url: str, video_id: str, lang: str = "ja", 
                 cache_dir: Path = Path("cache"), 
                 temp_dir: Path = None,
                 task_state = None):
        self.url = url
        self.video_id = video_id
        self.lang = lang
        self.task_state = task_state
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_file = self.cache_dir / f"{video_id}_{lang}.json"
        
        # 一時ディレクトリ（VTT ファイルダウンロード先）
        if temp_dir is None:
            temp_dir = Path(__file__).parent / "temp_data" / video_id
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _is_japanese_code(code: str) -> bool:
        """言語コードが日本語系（ja, ja-JP, ja-origなど）か判定する。"""
        if not code:
            return False
        base = code.lower().replace("_", "-").split("-")[0]
        return base == "ja"

    @staticmethod
    def _is_english_code(code: str) -> bool:
        """言語コードが英語系（en, en-US, en-GB, en-origなど）か判定する。"""
        if not code:
            return False
        base = code.lower().replace("_", "-").split("-")[0]
        return base == "en"

    def _is_valid_cache_for_requested_lang(self, entries: List[Dict]) -> bool:
        """キャッシュ内の字幕テキストが妥当な言語（日本語または英語フォールバック）か判定する。
        過去の取得でアラビア語などの意図しない言語がキャッシュされている場合は無効化する。
        """
        if not entries:
            return False
        sample_text = " ".join(e.get("text", "") for e in entries[:30])
        # 日本語文字（ひらがな、カタカナ、漢字）が含まれていれば日本語字幕として有効
        if re.search(r'[぀-ゟ゠-ヿ一-鿿]', sample_text):
            return True
        # 日本語がない場合、英字が主体（70%以上）であれば英語フォールバックとして有効
        clean = re.sub(r'&[a-zA-Z]+;', ' ', sample_text)
        letters = [c for c in clean if c.isalpha()]
        if letters:
            latin_count = sum(1 for c in letters if ('a' <= c <= 'z' or 'A' <= c <= 'Z'))
            if (latin_count / len(letters)) >= 0.7:
                return True
        # 日本語でも英語でもない言語のみの場合はキャッシュ無効
        return False

    def fetch(self) -> List[Dict]:
        """字幕を取得し、リスト `[{"start": float, "text": str}, ...]` で返す。
        キャッシュがあればそれを利用する。
        """
        # 1. キャッシュがあればロードして返す
        if self.cache_file.exists():
            try:
                with open(self.cache_file, "r", encoding="utf-8") as f:
                    entries = json.load(f)
                if self._is_valid_cache_for_requested_lang(entries):
                    return entries
                else:
                    print(f"既存のキャッシュ ({self.cache_file}) の言語が適切でないため、再取得します。")
            except Exception as e:
                print(f"キャッシュの読み込みに失敗しました: {e}")

        # 2. 字幕の取得処理
        try:
            entries = self._get_subtitles_from_youtube()
            if entries:
                # キャッシュに保存
                with open(self.cache_file, "w", encoding="utf-8") as f:
                    json.dump(entries, f, ensure_ascii=False, indent=2)
                return entries
        except Exception as e:
            print(f"字幕の取得中にエラーが発生しました: {e}")

        return []

    def _find_best_vtt_url(self, info: dict) -> tuple[Optional[str], Optional[str]]:
        """字幕メタデータから、YouTubeの429エラーを誘発する自動翻訳(tlang)を除外した
        安全なオリジナル字幕のVTT URLと言語コードを探索する。
        
        優先順位:
        1. 日本語の手動字幕 (ja, ja-JP)
        2. 日本語のオリジナル自動字幕 (ja-orig, または tlang を含まない ja)
        3. 他言語の手動字幕 (en, etc.)
        4. 他言語のオリジナル自動字幕 (en-orig, uk-orig, etc.)
        """
        subtitles = info.get("subtitles", {}) or {}
        automatic_captions = info.get("automatic_captions", {}) or {}

        def extract_vtt_url(format_list: list, allow_tlang: bool = False) -> Optional[str]:
            for fmt in format_list:
                if fmt.get("ext") == "vtt":
                    url = fmt.get("url", "")
                    if allow_tlang or "tlang" not in url:
                        return url
            return None

        # 1. 日本語の手動字幕 (ja, ja-JP)
        ja_sub_candidates = ["ja", "ja-JP"] + [
            k for k in subtitles.keys() if self._is_japanese_code(k) and k not in ["ja", "ja-JP"]
        ]
        for lang_code in ja_sub_candidates:
            if lang_code in subtitles:
                url = extract_vtt_url(subtitles[lang_code], allow_tlang=False)
                if url:
                    print(f"手動字幕（日本語: {lang_code}）を検出しました。")
                    return url, lang_code

        # 2. 日本語のオリジナル自動字幕 (ja-orig, ja)
        ja_auto_candidates = ["ja-orig", "ja", "ja-JP"] + [
            k for k in automatic_captions.keys() if self._is_japanese_code(k) and k not in ["ja-orig", "ja", "ja-JP"]
        ]
        for lang_code in ja_auto_candidates:
            if lang_code in automatic_captions:
                url = extract_vtt_url(automatic_captions[lang_code], allow_tlang=False)
                if url:
                    print(f"オリジナル自動字幕（日本語: {lang_code}）を検出しました。")
                    return url, lang_code

        # 3. 英語の手動字幕 (en, en-US, en-GB, etc.)
        en_preferred = ["en", "en-US", "en-GB", "en-CA", "en-AU"]
        en_sub_candidates = [k for k in en_preferred if k in subtitles] + [
            k for k in subtitles.keys() if self._is_english_code(k) and k not in en_preferred
        ]
        for lang_code in en_sub_candidates:
            url = extract_vtt_url(subtitles[lang_code], allow_tlang=False)
            if url:
                print(f"手動字幕（英語: {lang_code}）を検出しました。")
                return url, lang_code

        # 4. 英語のオリジナル自動字幕 (en-orig, en, etc.)
        en_auto_orig = [k for k in automatic_captions.keys() if self._is_english_code(k) and k.endswith("-orig")]
        en_auto_candidates = en_auto_orig + [
            k for k in en_preferred if k in automatic_captions and k not in en_auto_orig
        ] + [
            k for k in automatic_captions.keys() if self._is_english_code(k) and k not in en_auto_orig and k not in en_preferred
        ]
        for lang_code in en_auto_candidates:
            url = extract_vtt_url(automatic_captions[lang_code], allow_tlang=False)
            if url:
                print(f"オリジナル自動字幕（英語: {lang_code}）を検出しました。")
                return url, lang_code

        # 5. 日本語も英語もない場合（他言語しかない場合）
        # 他言語の候補一覧を収集
        other_subs = [
            k for k in subtitles.keys() if not self._is_japanese_code(k) and not self._is_english_code(k)
        ]
        other_auto_orig = [
            k for k in automatic_captions.keys()
            if not self._is_japanese_code(k) and not self._is_english_code(k) and k.endswith("-orig")
        ]
        other_auto = [
            k for k in automatic_captions.keys()
            if not self._is_japanese_code(k) and not self._is_english_code(k) and not k.endswith("-orig")
        ]

        has_other_captions = bool(other_subs or other_auto_orig or other_auto)

        if has_other_captions:
            # ユーザーに確認を求める（task_state がある場合）
            if self.task_state:
                print("日本語または英語の文字起こしがありません。ユーザーの確認を待機中...")
                self.task_state.status = "waiting_subtitle_confirm"
                self.task_state.log("日本語または英語の文字起こしがありません。中止しますか？", self.task_state.progress)
                self.task_state.confirm_event.clear()
                self.task_state.confirm_event.wait()

                if self.task_state.confirm_response == "abort":
                    print("ユーザーにより字幕取得が中止されました。")
                    raise TaskCancelledException("日本語または英語の文字起こしがないため、ユーザーによって中止されました。")
                else:
                    self.task_state.status = "processing"
                    self.task_state.log("他言語の文字起こしを選択して処理を継続します。", self.task_state.progress)

            # 「いいえ（継続）」の場合、または task_state が無い場合は「アラビア語の次の言語」を選択
            def select_next_after_arabic(candidates: list) -> Optional[str]:
                if not candidates:
                    return None
                # アラビア語（ar, ar-*, ar_*）のインデックスを探す
                arabic_indices = [
                    i for i, c in enumerate(candidates)
                    if c.lower().replace("_", "-").split("-")[0] == "ar"
                ]
                if arabic_indices:
                    last_ar_idx = arabic_indices[-1]
                    if last_ar_idx + 1 < len(candidates):
                        return candidates[last_ar_idx + 1]
                # アラビア語の次がない、またはアラビア語が含まれない場合は、アラビア語以外で最初の候補
                non_arabic = [
                    c for c in candidates
                    if c.lower().replace("_", "-").split("-")[0] != "ar"
                ]
                if non_arabic:
                    return non_arabic[0]
                return candidates[0]

            # 手動字幕があれば優先
            if other_subs:
                chosen = select_next_after_arabic(other_subs)
                if chosen and chosen in subtitles:
                    url = extract_vtt_url(subtitles[chosen], allow_tlang=False)
                    if url:
                        print(f"他言語の手動字幕（アラビア語の次: {chosen}）を検出しました。")
                        return url, chosen

            # オリジナル自動字幕（-orig）
            if other_auto_orig:
                chosen = select_next_after_arabic(other_auto_orig)
                if chosen and chosen in automatic_captions:
                    url = extract_vtt_url(automatic_captions[chosen], allow_tlang=False)
                    if url:
                        print(f"他言語のオリジナル自動字幕（アラビア語の次: {chosen}）を検出しました。")
                        return url, chosen

            # 通常の自動字幕
            if other_auto:
                chosen = select_next_after_arabic(other_auto)
                if chosen and chosen in automatic_captions:
                    url = extract_vtt_url(automatic_captions[chosen], allow_tlang=False)
                    if url:
                        print(f"他言語の自動字幕（アラビア語の次: {chosen}）を検出しました。")
                        return url, chosen

        return None, None

    def _download_vtt_from_url(self, vtt_url: str) -> Optional[str]:
        """VTT URL から直接テキストをダウンロードする。"""
        max_retries = 2
        for attempt in range(max_retries):
            try:
                req = urllib.request.Request(
                    vtt_url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
                    }
                )
                with urllib.request.urlopen(req, timeout=30) as response:
                    return response.read().decode("utf-8")
            except Exception as e:
                print(f"VTT の直接ダウンロードに失敗しました (試行 {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(3)
        return None

    def _get_subtitles_from_youtube(self) -> List[Dict]:
        """動画の字幕を取得する。
        メタデータから 429 エラーの原因となる自動翻訳(tlang)を除外した
        安全な VTT URL を直接取得してパースする。
        """
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extractor_args": {
                "youtube": {
                    "player_client": ["android", "web"]
                }
            },
        }

        info = None
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(self.url, download=False)
        except Exception as e:
            print(f"動画メタデータの取得に失敗しました: {e}")

        if info:
            vtt_url, detected_lang = self._find_best_vtt_url(info)
            if vtt_url:
                vtt_content = self._download_vtt_from_url(vtt_url)
                if vtt_content:
                    print(f"字幕データ（言語: {detected_lang}）の直接ダウンロードに成功しました。")
                    return self._parse_vtt(vtt_content)

        # メタデータからの取得に失敗した場合はフォールバックとして CLI を実行
        print("メタデータから直接取得できなかったため、フォールバック方式でダウンロードします...")
        vtt_file = self._download_vtt_with_ytdlp_fallback(lang=self.lang)
        if not vtt_file:
            # 日本語が無い場合は英語を優先
            vtt_file = self._download_vtt_with_ytdlp_fallback(lang="en.*,en")
        if not vtt_file:
            vtt_file = self._download_vtt_with_ytdlp_fallback(lang=None)

        if vtt_file and os.path.exists(vtt_file):
            try:
                with open(vtt_file, "r", encoding="utf-8") as f:
                    vtt_content = f.read()
                return self._parse_vtt(vtt_content)
            except Exception as e:
                print(f"VTT ファイルの読み込みに失敗しました: {e}")

        print("利用可能な字幕が見つかりませんでした。")
        return []
    
    def _download_vtt_with_ytdlp_fallback(self, subtitle_type: str = "both", lang: str = None) -> str:
        """フォールバック用: yt-dlp コマンドで VTT ファイルをダウンロードする。"""
        # 既存の古い VTT ファイルを削除してクリーンにする
        if self.temp_dir.exists():
            for f in self.temp_dir.glob("*.vtt"):
                try:
                    f.unlink()
                except Exception as e:
                    print(f"古い VTT ファイル {f} のクリーンアップに失敗: {e}")

        # yt-dlp コマンドのオプション構築
        # Python 仮想環境の yt_dlp を直接実行し、429対策として extractor-args を指定
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-update",
            "--skip-download",
            "--extractor-args", "youtube:player_client=android,web",
            "--sub-format", "vtt",
        ]
        
        # 字幕オプション
        if subtitle_type == "both":
            cmd.extend(["--write-subs", "--write-auto-subs"])
        elif subtitle_type == "manual":
            cmd.append("--write-subs")
        elif subtitle_type == "auto":
            cmd.append("--write-auto-subs")
        
        # 言語指定（lang が指定されている場合）
        if lang:
            cmd.append("--sub-langs")
            cmd.append(lang)
        
        # 出力パターン（ファイル名テンプレート）
        output_template = os.path.join(str(self.temp_dir), "%(id)s.%(ext)s")
        cmd.append("-o")
        cmd.append(output_template)
        
        # URL
        cmd.append(self.url)
        
        # yt-dlp を実行
        max_retries = 2
        for attempt in range(max_retries):
            try:
                print(f"字幕ダウンロード中 (試行 {attempt + 1}/{max_retries}): {' '.join(cmd)}")
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=60
                )
                
                if result.returncode != 0:
                    error_output = result.stderr or result.stdout or ""
                    print(f"yt-dlp エラー: {error_output}")
                    if "429" in error_output or "Too Many Requests" in error_output:
                        print("YouTube からのリクエスト制限（HTTP Error 429）を検知しました。")
                    if attempt < max_retries - 1:
                        print("字幕のダウンロードに失敗しました。5秒後にリトライします。")
                        time.sleep(5)
                        continue
                    return None
                
                print(f"yt-dlp 出力: {result.stdout}")
                
                # ダウンロードされたファイルを探索する
                vtt_files = list(self.temp_dir.glob("*.vtt"))
                if vtt_files:
                    # 日本語、英語、その他の順で優先ソート
                    def lang_priority(p: Path) -> int:
                        name = p.name.lower()
                        parts = name.split(".")
                        if len(parts) >= 3:
                            lang_part = parts[-2]
                            if lang_part.startswith("ja"):
                                return 1
                            if lang_part.startswith("en"):
                                return 2
                        return 3

                    vtt_files.sort(key=lang_priority)
                    vtt_file = vtt_files[0]
                    print(f"VTT ファイルを取得しました: {vtt_file}")
                    return str(vtt_file)
                else:
                    print(f"VTT ファイルが見つかりません。タイプ: {subtitle_type}, 言語: {lang}")
                    return None
                    
            except subprocess.TimeoutExpired:
                print("yt-dlp コマンドがタイムアウトしました。")
                if attempt < max_retries - 1:
                    print("5秒後にリトライします。")
                    time.sleep(5)
                    continue
                return None
            except FileNotFoundError:
                print("yt-dlp コマンドが見つかりません。インストールしてください: pip install yt-dlp")
                return None
            except Exception as e:
                print(f"yt-dlp 実行中にエラーが発生しました: {e}")
                if attempt < max_retries - 1:
                    print("5秒後にリトライします。")
                    time.sleep(5)
                    continue
                return None

    def _parse_vtt(self, vtt_text: str) -> List[Dict]:
        """WebVTT 形式のテキストを解析してリスト `[{"start": float, "text": str}]` に変換する。
        ユーザー指定のクレンジングルールを適用し、自動生成字幕特有の重複を排除して読みやすさを向上させる。
        """
        lines = vtt_text.splitlines()
        temp_entries = []
        
        # タイムスタンプ行パターン: "00:01:23.456 --> 00:01:25.789" または "01:23.456 --> 01:25.789"
        time_pattern = re.compile(r'(?:(\d{2}):)?(\d{2}):(\d{2})[.,](\d{3})\s+-->\s+')
        
        current_start = None
        current_text_lines = []
        
        for line in lines:
            line = line.strip()
            
            # 空行、タイムスタンプ（-->）を含む行、数字のみの行、WEBVTTヘッダー、メタデータ行を除外
            if not line or "-->" in line or line.isdigit() or line == "WEBVTT" or line.startswith("Kind:") or line.startswith("Language:"):
                # タイムスタンプ行は時間の抽出に必要なので、ここで判定して処理
                match = time_pattern.match(line)
                if match:
                    # 以前のブロックを確定して保存
                    if current_start is not None and current_text_lines:
                        self._add_clean_entry(temp_entries, current_start, current_text_lines)
                        current_text_lines = []
                    
                    # 新しいタイムスタンプを解析して秒に変換
                    time_str = line.split("-->")[0].strip()
                    parts = time_str.split(":")
                    if len(parts) == 3:  # hh:mm:ss.mmm
                        h, m, s = parts
                        sec = float(h) * 3600 + float(m) * 60 + float(s.replace(',', '.'))
                    elif len(parts) == 2:  # mm:ss.mmm
                        m, s = parts
                        sec = float(m) * 60 + float(s.replace(',', '.'))
                    else:
                        sec = 0.0
                    current_start = sec
                continue
            
            if current_start is not None:
                current_text_lines.append(line)
                
        # 最後のブロックを処理
        if current_start is not None and current_text_lines:
            self._add_clean_entry(temp_entries, current_start, current_text_lines)
            
        # 最終的な entries リストを構築 (raw_text キーを排除)
        entries = []
        for entry in temp_entries:
            entries.append({
                "start": entry["start"],
                "text": entry["text"]
            })
        return entries

    def _add_clean_entry(self, temp_entries: List[Dict], start_time: float, text_lines: List[str]):
        """テキスト行をクレンジングし、重複を排除して一時エントリーリストに追加する。"""
        cleaned_lines = []
        for line in text_lines:
            # タグの除去
            line = re.sub(r'<[^>]+>', '', line).strip()
            # 重複スペースの除去
            line = re.sub(r'\s+', ' ', line)
            if line:
                cleaned_lines.append(line)
                
        if not cleaned_lines:
            return

        # 行を結合
        raw_text = " ".join(cleaned_lines).strip()
        text = raw_text
        
        # 直前のエントリーとの重複排除（自動生成字幕の累積表示対策）
        if temp_entries:
            prev_raw_text = temp_entries[-1]["raw_text"]
            
            # 1. 完全一致なら追加しない
            if raw_text == prev_raw_text:
                return
                
            # 2. 直前のブロックの生のテキストが、今回のテキストの開始部分と一致する場合、重複部分を除去
            if raw_text.startswith(prev_raw_text):
                text = raw_text[len(prev_raw_text):].strip()
            # 3. 今回のテキストが直前のテキストに含まれる場合は追加しない（スクロールアウト対策）
            elif raw_text in prev_raw_text:
                return
                
        if text:
            temp_entries.append({
                "start": start_time,
                "text": text,
                "raw_text": raw_text
            })

