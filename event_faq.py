"""Extract ordered, plain-text questions and answers from the event's FAQ."""
import copy
import re

from bs4 import BeautifulSoup, Tag


def faq_text(element: Tag) -> str:
    element = copy.deepcopy(element)
    for node in element.select('script,style,noscript,svg'):
        node.decompose()
    for br in element.select('br'):
        br.replace_with('\n')
    for block in element.select('p,li,div'):
        block.insert_before('\n')
        block.insert_after('\n')
    lines = [' '.join(line.split()) for line in element.get_text().split('\n')]
    value = '\n'.join(line for line in lines if line)
    if not value:
        raise ValueError('Empty FAQ question or answer')
    return value


def visible_pair(item: Tag) -> dict[str, str]:
    children = item.find_all(recursive=False)
    if (len(children) != 2 or children[0].name != 'summary' or children[1].name not in {'p', 'div'}
            or any(s.strip() for s in item.find_all(string=True, recursive=False)) or item.find('details')):
        raise ValueError('Unsupported FAQ answer layout')
    return {'question': faq_text(children[0]), 'answer': faq_text(children[1])}


def faq_layout(root: Tag) -> tuple[list[Tag], list[Tag]]:
    """Return the section pieces to exclude from prose, and the actual Q&A cards."""
    headings = [h for h in root.select('h1,h2,h3,h4,h5,h6')
                if re.fullmatch(r'(?:❓\s*)?(?:Perguntas Frequentes|FAQ)(?:\s*\(.+\))?',
                                ' '.join(h.get_text(' ', strip=True).split()), re.I)]
    marked = root.select('.pr-faq-item')
    if not headings and not marked:
        return [], []
    if len(headings) != 1:
        raise ValueError('Missing or ambiguous FAQ heading')
    heading = headings[0]
    region = [heading]
    blocks = []
    for sibling in heading.find_next_siblings():
        if sibling.name in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}:
            break
        blocks.append(sibling)
    if blocks and blocks[0].name == 'p':
        region.append(blocks.pop(0))  # Optional introductory caption.
    if not blocks and heading.parent.parent.name == 'section':
        blocks = list(heading.parent.find_next_siblings())
    region.extend(blocks)
    if len(blocks) == 1 and blocks[0].name == 'div':
        if any(s.strip() for s in blocks[0].find_all(string=True, recursive=False)):
            raise ValueError('Unparsed text in FAQ list')
        blocks = blocks[0].find_all(recursive=False)
    if not blocks or any(t.name != 'details' for t in blocks) or set(map(id, marked)) - set(map(id, blocks)):
        raise ValueError('FAQ heading without a supported list of Q&A items')
    return region, blocks


def schema_faq(nodes: list[dict]) -> list[dict[str, str]]:
    if not nodes:
        return []
    if len(nodes) != 1:
        raise ValueError('Ambiguous FAQPage schemas')
    entries = nodes[0].get('mainEntity')
    if not isinstance(entries, list) or not entries:
        raise ValueError('FAQPage without a question list')
    pairs = []
    for entry in entries:
        answer = entry.get('acceptedAnswer') if isinstance(entry, dict) else None
        if not isinstance(answer, dict) or answer.get('@type') != 'Answer' or entry.get('@type') != 'Question':
            raise ValueError('Invalid FAQPage question/answer')
        values = (entry.get('name'), answer.get('text'))
        if not all(isinstance(v, str) for v in values):
            raise ValueError('Missing FAQPage question/answer text')
        q, a = (faq_text(BeautifulSoup(v, 'html.parser')) for v in values)
        pairs.append({'question': q, 'answer': a})
    return pairs


def page_faq(root: Tag | None, nodes: list[dict]) -> list[dict[str, str]]:
    description = root.select_one('.eventon_desc_in') if root else None
    _, items = faq_layout(description) if description else ([], [])
    visible = [visible_pair(item) for item in items]
    return visible or schema_faq(nodes)  # Never append the duplicate SEO copy.
