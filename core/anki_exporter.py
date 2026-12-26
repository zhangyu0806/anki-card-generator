#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Anki导出器
生成Anki .apkg文件
"""

from datetime import datetime
from html import escape
from time import time
from typing import List, Dict, Optional

import genanki

from .card_generator import AnkiCard, unique_cards
from .cloze import cloze_numbers, reveal_cloze


# Anki模型ID (固定值，保证每次导入不会创建重复模型)
MODEL_ID = 1607392319
DECK_ID = 2059400110


def _anki_field(text: str) -> str:
    """输入是纯文本。保留填空花括号，避免 HTML 和 Anki 字段分隔符改变原文。"""
    text = text.replace("\x1f", " ").replace("\r\n", "\n").replace("\r", "\n")
    return escape(text, quote=False).replace("\n", "<br>")


class AnkiModel:
    """Anki卡片模型"""
    
    @staticmethod
    def get_basic_model(bidirectional: bool = False):
        """基础问答模型"""
        model = genanki.Model(
            MODEL_ID + 2 if bidirectional else MODEL_ID,
            "AnkiCardGenerator Reversed" if bidirectional else "AnkiCardGenerator Model",
            fields=[
                {"name": "Front"},
                {"name": "Back"},
                {"name": "Tags"},
                {"name": "Source"},
            ],
            templates=[
                {
                    "name": "Card 1",
                    "qfmt": "<div class='card-front'>{{Front}}</div>",
                    "afmt": """
{{FrontSide}}

<hr class='answer-separator'>

<div class='card-back'>{{Back}}</div>

<div class='card-meta'>
<small>{{Tags}}<br>{{Source}}</small>
</div>

<style>
.card-front { font-size: 24px; text-align: center; padding: 20px; }
.card-back { font-size: 18px; padding: 20px; }
.card-meta { color: #666; margin-top: 20px; text-align: center; }
.answer-separator { margin: 20px 0; }
</style>
                    """,
                },
            ],
            css="""
.card {
    font-family: Arial;
    font-size: 20px;
    color: black;
    background-color: white;
}
            """
        )
        if bidirectional:
            forward = model.templates[0]
            model.templates.append({
                "name": "Reverse",
                "qfmt": forward["qfmt"].replace("{{Front}}", "{{Back}}"),
                "afmt": forward["afmt"].replace("{{Back}}", "{{Front}}"),
            })
        return model
    
    @staticmethod
    def get_cloze_model():
        """填空题模型"""
        return genanki.Model(
            MODEL_ID + 1,
            "Cloze Model",
            fields=[
                {"name": "Text"},
                {"name": "Back Extra"},
                {"name": "Tags"},
                {"name": "Source"},
            ],
            templates=[
                {
                    "name": "Cloze Card",
                    "qfmt": "{{cloze:Text}}",
                    "afmt": """
{{cloze:Text}}
{{#Back Extra}}<br>{{Back Extra}}{{/Back Extra}}

<div class='card-meta'>
<small>{{Tags}}<br>{{Source}}</small>
</div>
                    """,
                },
            ],
            model_type=genanki.Model.CLOZE
        )


class AnkiExporter:
    """Anki导出器"""
    
    def __init__(self, deck_name: str = "Anki学习卡片", bidirectional: bool = False):
        self.deck_name = deck_name
        self.model = AnkiModel.get_basic_model(bidirectional)
        self.cloze_model = AnkiModel.get_cloze_model()
        self.deck = genanki.Deck(DECK_ID, deck_name)
        self._seen = set()
        self.export_timestamp = None
        
    def add_cards(self, cards: List[AnkiCard]) -> None:
        """添加卡片到牌组"""
        for card in cards:
            if card.note_key in self._seen:
                continue
            model = self.cloze_model if card.card_type == "cloze" else self.model
            fields = [card.front, card.back, ", ".join(card.tags), card.source]
            # 保留旧问答笔记的 GUID。不同模型不能用同一 GUID 覆盖已导入的笔记。
            identity = [*(card.original_sides or card.note_key), *fields[2:]]
            if model.model_id != MODEL_ID:
                identity.insert(0, str(model.model_id))
            # 单独导出与合并导出的同一页使用相同 GUID，文件名只用于展示。
            fields[3] = card.display_source
            if card.card_type == "cloze":
                # Anki 会在背面自动揭示原句，额外字段只保留不同的补充说明。
                if not cloze_numbers(card.front):
                    raise ValueError("填空卡正面需要有效的填空标记，例如 {{c1::答案}}")
                if reveal_cloze(card.front) == card.back:
                    fields[1] = ""
            note = genanki.Note(
                model=model,
                fields=[_anki_field(value) for value in fields],
                tags=["_".join(t.split()) for t in card.tags if t.strip()],
                guid=genanki.guid_for(*identity),
            )
            self.deck.add_note(note)
            self._seen.add(card.note_key)
    
    def export(self, output_path: str) -> str:
        """导出为.apkg文件"""
        self.export_timestamp = time()
        genanki.Package(self.deck).write_to_file(output_path, timestamp=self.export_timestamp)
        return output_path
    
    def get_stats(self) -> Dict:
        """获取统计信息"""
        return {
            "deck_name": self.deck_name,
            "note_count": len(self.deck.notes),
            "card_count": sum(len(note.cards) for note in self.deck.notes),
            "modified": int(self.export_timestamp) if self.export_timestamp else None,
            "export_time": datetime.now().isoformat()
        }


class QuizletExporter:
    """Quizlet格式导出器"""
    
    @staticmethod
    def export(cards: List[AnkiCard], output_path: str) -> str:
        """导出为Quizlet兼容的CSV格式"""
        import csv
        
        with open(output_path, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(["Term", "Definition"])  # Quizlet格式
            
            for card in cards:
                writer.writerow(card.plain_sides())
        
        return output_path


class FlashcardsExporter:
    """Flashcards格式导出器"""
    
    @staticmethod
    def export(cards: List[AnkiCard], output_path: str) -> str:
        """导出为通用JSON格式"""
        import json
        
        data = []
        for card in cards:
            front, back = card.plain_sides()
            record = {"front": front, "back": back, "tags": card.tags}
            if card.source_file:
                record["source"] = card.display_source
            data.append(record)
        
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        
        return output_path


def export_cards(
    cards: List[AnkiCard],
    deck_name: str = "Anki学习卡片",
    output_format: str = "apkg",
    output_dir: str = "output",
    bidirectional: bool = False,
    *,
    filename_prefix: Optional[str] = None,
    anki_stats: Optional[Dict] = None,
) -> Dict[str, str]:
    """
    导出卡片
    
    Args:
        cards: 卡片列表
        deck_name: 牌组名称
        output_format: 输出格式 (apkg, quizlet, flashcards, all)
        output_dir: 输出目录
        bidirectional: 为 Anki 问答卡和概念卡增加反向模板
        filename_prefix: 文件名前缀，与导入 Anki 后的牌组名分开
        anki_stats: 如提供，写入实际导出的 Anki 复习卡统计
    
    Returns:
        导出文件路径字典
    """
    import os
    os.makedirs(output_dir, exist_ok=True)
    cards = unique_cards(cards)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = filename_prefix or deck_name
    results = {}
    
    if output_format in ["apkg", "all"]:
        apkg_path = f"{output_dir}/{prefix}_{timestamp}.apkg"
        exporter = AnkiExporter(deck_name, bidirectional=bidirectional)
        exporter.add_cards(cards)
        exporter.export(apkg_path)
        if anki_stats is not None:
            anki_stats.update(exporter.get_stats())
        results["apkg"] = apkg_path
    
    if output_format in ["quizlet", "all"]:
        csv_path = f"{output_dir}/{prefix}_{timestamp}_quizlet.csv"
        QuizletExporter.export(cards, csv_path)
        results["quizlet"] = csv_path
    
    if output_format in ["flashcards", "all"]:
        json_path = f"{output_dir}/{prefix}_{timestamp}_flashcards.json"
        FlashcardsExporter.export(cards, json_path)
        results["flashcards"] = json_path
    
    return results


def main():
    """测试代码"""
    from .card_generator import AnkiCard
    
    # 测试卡片
    test_cards = [
        AnkiCard(
            front="什么是机器学习？",
            back="机器学习是人工智能的一个分支，它使计算机能够从数据中学习。",
            card_type="qa",
            tags=["AI", "第一章"],
            source="第10页"
        ),
        AnkiCard(
            front="深度学习",
            back="深度学习是机器学习的一个子集，使用神经网络模拟人脑。",
            card_type="concept",
            tags=["AI", "第二章"],
            source="第15页"
        ),
    ]
    
    # 导出测试
    results = export_cards(test_cards, deck_name="测试牌组", output_format="all")
    
    print("✅ 导出完成:")
    for format_type, path in results.items():
        print(f"  {format_type}: {path}")


if __name__ == "__main__":
    main()
