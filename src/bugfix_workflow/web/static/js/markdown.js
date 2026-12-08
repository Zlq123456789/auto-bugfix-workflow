function sanitizeMarkdownUrl(rawUrl) {
  const cleaned = String(rawUrl ?? '').trim().replace(/&amp;/g, '&');
  if (!cleaned) return '';
  if (cleaned.startsWith('/') || cleaned.startsWith('#')) return escapeHtml(cleaned);
  if (/^(https?:|mailto:)/i.test(cleaned)) return escapeHtml(cleaned);
  return '';
}

function renderMarkdownEmphasis(text) {
  return text
    .replace(/\*\*\*(?!\s)([^\n]+?\S)\*\*\*/g, '<strong><em>$1</em></strong>')
    .replace(/\*\*(?!\s)([^\n]+?\S|\S)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^\w\u0000])__(?!\s)([^\n]+?\S|\S)__(?![\w\u0000])/g, '$1<strong>$2</strong>')
    .replace(/~~(?!\s)([^\n]+?\S|\S)~~/g, '<del>$1</del>')
    .replace(/\*(?!\s)([^\n*]*?\S)\*/g, '<em>$1</em>')
    .replace(/(^|[^\w\u0000])_(?!\s)([^\n_]*?\S)_(?![\w\u0000])/g, '$1<em>$2</em>');
}

function renderMarkdownInline(raw) {
  const codeSpans = [];
  let text = String(raw ?? '').replace(/(`+)([^\n]*?)\1/g, (_, ticks, content) => {
    const trimmed = (ticks.length > 1 && content.startsWith(' ') && content.endsWith(' '))
      ? content.slice(1, -1)
      : content;
    const idx = codeSpans.length;
    codeSpans.push(`<code>${escapeHtml(trimmed)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  text = escapeHtml(text);

  const escapedChars = [];
  text = text.replace(/\\([\\`*_{}[\]()#+\-.!~|])/g, (_, ch) => {
    const idx = escapedChars.length;
    escapedChars.push(ch);
    return `\u0000ESC${idx}\u0000`;
  });

  const links = [];
  text = text.replace(/!\[([^\]]*)\]\(((?:[^()\s]+|\([^()\s]*\))+)(?:\s+&quot;[^&]*&quot;)?\)/g, (_, alt, url) => {
    const safeUrl = sanitizeMarkdownUrl(url);
    if (!safeUrl) return alt;
    const idx = links.length;
    links.push(`<img src="${safeUrl}" alt="${alt}" style="max-width:100%;border-radius:4px;" />`);
    return `\u0000LINK${idx}\u0000`;
  });
  text = text.replace(/\[([^\]]+)\]\(((?:[^()\s]+|\([^()\s]*\))+)(?:\s+&quot;[^&]*&quot;)?\)/g, (_, label, url) => {
    const safeUrl = sanitizeMarkdownUrl(url);
    if (!safeUrl) return label;
    const idx = links.length;
    links.push(`<a href="${safeUrl}" target="_blank" rel="noopener noreferrer">${renderMarkdownEmphasis(label)}</a>`);
    return `\u0000LINK${idx}\u0000`;
  });
  text = text.replace(/(https?:\/\/[^\s<>\u0000]+)/g, (url) => {
    const match = url.match(/^(.*?)([.,;:!?)]+)$/);
    const core = match ? match[1] : url;
    const trailing = match ? match[2] : '';
    const safeUrl = sanitizeMarkdownUrl(core);
    if (!safeUrl) return url;
    const idx = links.length;
    links.push(`<a href="${safeUrl}" target="_blank" rel="noopener noreferrer">${core}</a>`);
    return `\u0000LINK${idx}\u0000${trailing}`;
  });

  text = renderMarkdownEmphasis(text);

  text = text.replace(/\u0000LINK(\d+)\u0000/g, (_, idx) => links[Number(idx)] ?? '');
  text = text.replace(/\u0000ESC(\d+)\u0000/g, (_, idx) => escapedChars[Number(idx)] ?? '');
  text = text.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSpans[Number(idx)] ?? '');
  return text;
}

function splitTableRow(line) {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  const cells = [];
  let cur = '';
  let inCode = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === '\\' && i + 1 < s.length && s[i + 1] === '|') {
      cur += '|';
      i++;
      continue;
    }
    if (ch === '`') inCode = !inCode;
    if (ch === '|' && !inCode) {
      cells.push(cur.trim());
      cur = '';
      continue;
    }
    cur += ch;
  }
  cells.push(cur.trim());
  return cells;
}

function isTableSeparator(line) {
  return /^ {0,3}\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$/.test(line)
    || /^ {0,3}\|\s*:?-{2,}:?\s*\|\s*$/.test(line);
}

function parseTableAlignments(sepLine) {
  return splitTableRow(sepLine).map(cell => {
    const t = cell.trim();
    if (t.startsWith(':') && t.endsWith(':')) return 'center';
    if (t.endsWith(':')) return 'right';
    if (t.startsWith(':')) return 'left';
    return '';
  });
}

function renderMarkdown(md) {
  const normalized = String(md ?? '').replace(/\r\n?/g, '\n');
  if (!normalized.trim()) return '';
  const lines = normalized.split('\n');
  const out = [];
  let i = 0;

  const isBlockBoundary = (line) => {
    if (!line.trim()) return true;
    if (/^ {0,3}(```|~~~)/.test(line)) return true;
    if (/^ {0,3}#{1,6}(?:\s|$)/.test(line)) return true;
    if (/^ {0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) return true;
    if (/^ {0,3}>\s?/.test(line)) return true;
    if (/^\s*(?:[-*+]|\d+\.)\s+/.test(line)) return true;
    return false;
  };

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block
    const fenceMatch = line.match(/^ {0,3}(```+|~~~+)\s*([^\s`]*).*$/);
    if (fenceMatch) {
      const fenceChar = fenceMatch[1][0];
      const fenceLen = fenceMatch[1].length;
      const lang = fenceMatch[2] || '';
      const closeRe = new RegExp(`^ {0,3}${fenceChar}{${fenceLen},}\\s*$`);
      const codeLines = [];
      i++;
      while (i < lines.length && !closeRe.test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      const langAttr = lang ? ` data-lang="${escapeHtml(lang)}"` : '';
      out.push(`<pre class="md-code-block"><code class="mono"${langAttr}>${escapeHtml(codeLines.join('\n'))}</code></pre>`);
      continue;
    }

    // Horizontal rule
    if (/^ {0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      out.push('<hr />');
      i++;
      continue;
    }

    // ATX heading
    const headingMatch = line.match(/^ {0,3}(#{1,6})\s+(.+?)(?:\s+#+)?\s*$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      out.push(`<h${level}>${renderMarkdownInline(headingMatch[2])}</h${level}>`);
      i++;
      continue;
    }

    // Blockquote
    if (/^ {0,3}>\s?/.test(line)) {
      const quoteLines = [];
      while (i < lines.length && (/^ {0,3}>\s?/.test(lines[i]) || (lines[i].trim() && !isBlockBoundary(lines[i])))) {
        quoteLines.push(lines[i].replace(/^ {0,3}>\s?/, ''));
        i++;
      }
      out.push(`<blockquote>${renderMarkdown(quoteLines.join('\n'))}</blockquote>`);
      continue;
    }

    // GFM Table
    if (line.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      const aligns = parseTableAlignments(lines[i + 1]);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|') && !isBlockBoundary(lines[i])) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      const ths = headers.map((h, col) => {
        const al = aligns[col] ? ` style="text-align:${aligns[col]}"` : '';
        return `<th${al}>${renderMarkdownInline(h)}</th>`;
      }).join('');
      const trs = rows.map(row => {
        const tds = headers.map((_, col) => {
          const al = aligns[col] ? ` style="text-align:${aligns[col]}"` : '';
          return `<td${al}>${renderMarkdownInline(row[col] ?? '')}</td>`;
        }).join('');
        return `<tr>${tds}</tr>`;
      }).join('');
      out.push(`<table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table>`);
      continue;
    }

    // Ordered / unordered lists (supports nesting via indentation)
    const listStart = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
    if (listStart) {
      const stack = [];
      const closeToDepth = (targetIndent) => {
        while (stack.length && stack[stack.length - 1].indent > targetIndent) {
          const top = stack.pop();
          out.push(`</li></${top.tag}>`);
        }
      };
      while (i < lines.length) {
        const cur = lines[i];
        if (!cur.trim()) {
          let look = i + 1;
          while (look < lines.length && !lines[look].trim()) look++;
          if (look < lines.length && /^\s*(?:[-*+]|\d+\.)\s+/.test(lines[look])) {
            i = look;
            continue;
          }
          break;
        }
        const m = cur.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (!m) {
          if (/^\s{2,}\S/.test(cur) && stack.length) {
            out.push(`<br />${renderMarkdownInline(cur.trim())}`);
            i++;
            continue;
          }
          break;
        }
        const indent = m[1].replace(/\t/g, '  ').length;
        const tag = /\d+\./.test(m[2]) ? 'ol' : 'ul';
        let itemText = m[3];
        let taskPrefix = '';
        let itemClass = '';
        const taskMatch = itemText.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskMatch && tag === 'ul') {
          const checked = taskMatch[1].toLowerCase() === 'x';
          taskPrefix = `<input type="checkbox" disabled${checked ? ' checked' : ''} />`;
          itemClass = ' class="md-task-item"';
          itemText = taskMatch[2];
        }

        if (!stack.length || indent > stack[stack.length - 1].indent) {
          out.push(`<${tag}>`);
          stack.push({ indent, tag });
        } else {
          closeToDepth(indent);
          if (!stack.length || stack[stack.length - 1].tag !== tag) {
            if (stack.length) {
              const prev = stack.pop();
              out.push(`</li></${prev.tag}>`);
            }
            out.push(`<${tag}>`);
            stack.push({ indent, tag });
          } else {
            out.push('</li>');
          }
        }
        out.push(`<li${itemClass}>${taskPrefix}${renderMarkdownInline(itemText)}`);
        i++;
      }
      while (stack.length) {
        const top = stack.pop();
        out.push(`</li></${top.tag}>`);
      }
      continue;
    }

    // Paragraph
    const paraLines = [];
    while (i < lines.length && lines[i].trim() && !isBlockBoundary(lines[i])) {
      if (lines[i].includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) break;
      paraLines.push(lines[i]);
      i++;
    }
    if (paraLines.length) {
      out.push(`<p>${paraLines.map(l => renderMarkdownInline(l)).join('<br />')}</p>`);
    } else {
      i++;
    }
  }

  return out.join('\n');
}

function renderReport(markdownText) {
  const el = document.getElementById('reportViewer');
  if (!el) return;
  const raw = String(markdownText ?? '').trim();
  if (!raw) {
    el.innerHTML = '<div class="report-md-empty">(暂无报告)</div>';
    return;
  }
  el.innerHTML = renderMarkdown(raw);
}


function buildDiffHtml(diffText) {
  if (!diffText.trim()) {
    return '<div style="padding:14px; color:var(--ink-muted);">暂无代码改动</div>';
  }
  return diffText.split('\n').map(line => {
    let cls = 'diff-line';
    if (line.startsWith('diff --git') || line.startsWith('--- ') || line.startsWith('+++ ')) cls += ' diff-file';
    else if (line.startsWith('@@')) cls += ' diff-hunk';
    else if (line.startsWith('+')) cls += ' diff-add';
    else if (line.startsWith('-')) cls += ' diff-del';
    return `<div class="${cls}">${escapeHtml(line)}</div>`;
  }).join('');
}

function renderDiff(diffText) {
  document.getElementById('diffViewer').innerHTML = buildDiffHtml(diffText);
}
