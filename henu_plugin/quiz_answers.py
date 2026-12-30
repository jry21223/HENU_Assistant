"""把私聊中按题号排列的答案转换为当前测验的草稿。"""
import re
import unicodedata

_LINE = re.compile(r'(?:第\s*)?([0-9０-９]{1,3})\s*题?\s*[:：]\s*(.*)')


def numbered_line_count(text):
    return sum(_LINE.fullmatch(line.strip()) is not None for line in text.splitlines())


def numbered_answers(text, questions):
    by_number = {q['number']: q for q in questions}
    answers = {}
    for index, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        match = _LINE.fullmatch(line.strip())
        if not match:
            raise ValueError(f'第 {index} 行格式不完整，请按“题号：答案”逐行填写。')
        number, raw = int(match[1]), match[2].strip()
        question = by_number.get(number)
        if not question:
            raise ValueError(f'第 {number} 题超出当前测验范围。')
        identifier = question['problem_id']
        if identifier in answers:
            raise ValueError(f'第 {number} 题重复，请每题只写一行。')
        kind = question['type']
        if kind == 'FillBlank':
            slots = question['blank_numbers']
            parts = [part.strip() for part in raw.split('、')]
            if len(parts) != len(slots) or not all(parts):
                raise ValueError(f'第 {number} 题需要 {len(slots)} 个非空答案，请用顿号分隔。')
            answers[identifier] = dict(zip(map(str, slots), parts, strict=True))
        elif kind in {'MultipleChoice', 'MultipleChoiceMA'}:
            labels = {item['Label'] for item in question['choices']}
            value = unicodedata.normalize('NFKC', raw)
            parts = re.split(r'\s*[,、]\s*|\s+', value)
            if value not in labels and len(parts) == 1 and all(len(label) == 1 for label in labels):
                parts = list(value)
            parts = [part if part in labels else part.upper() for part in parts]
            if (not parts or len(set(parts)) != len(parts) or not set(parts) <= labels
                    or kind == 'MultipleChoice' and len(parts) != 1):
                raise ValueError(f'第 {number} 题请核对选项、单多选及重复项。')
            answers[identifier] = parts
        else:
            raise ValueError(f'第 {number} 题暂不支持，请在官方页面核对。')
    return answers
