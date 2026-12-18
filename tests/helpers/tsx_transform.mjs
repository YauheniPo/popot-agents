// Minimal line-preserving JSX transform for the repository's UI component tests.
// It keeps every newline in place so V8 coverage lines match the original TSX.
const TAG_HELPERS = {
  a: '$a', article: '$A', br: '$b', button: '$B', code: '$c', details: '$D',
  div: '$d', h2: '$2', h3: '$3', output: '$o', p: '$p', pre: '$P',
  section: '$S', span: '$n', strong: '$t', summary: '$m',
};
const JSX_PREV = new Set([
  'start', '(', '[', '{', ',', ';', ':', '?', '=', '=>', '&&', '||', '??',
  '!', '~', '+', '-', '*', '%', 'return', 'case', 'throw', 'else', 'do',
  'yield', 'await',
]);
const MULTI_OPS = [
  '===', '!==', '>>>', '**=', '<<=', '>>=', '=>', '&&', '||', '??', '?.',
  '<=', '>=', '==', '!=', '+=', '-=', '*=', '/=', '%=', '++', '--', '...',
  '<<', '>>', '&=', '|=', '^=',
];
const REGEX_PREV = new Set(JSX_PREV);

function commentOnlyContainer(text) {
  let pos = 0;
  while (true) {
    while (pos < text.length && /\s/.test(text[pos])) pos++;
    if (text.startsWith('/*', pos)) {
      const end = text.indexOf('*/', pos + 2);
      if (end < 0) return '';
      pos = end + 2;
      continue;
    }
    if (text.startsWith('//', pos)) {
      while (pos < text.length && text[pos] !== '\r' && text[pos] !== '\n') pos++;
      continue;
    }
    return text[pos] === '}' ? text.slice(0, pos + 1) : '';
  }
}

function isNameStart(ch) {
  return ch !== undefined && /[A-Za-z_$]/.test(ch);
}
function isNamePart(ch) {
  return ch !== undefined && /[A-Za-z0-9_$]/.test(ch);
}
function isAttrPart(ch) {
  return ch !== undefined && /[A-Za-z0-9_$:-]/.test(ch);
}
function newlineCount(text) {
  return (text.match(/\r\n|\n|\r/g) ?? []).length;
}
function cleanText(raw) {
  const lines = raw.split(/\r\n|\n|\r/);
  let value = '';
  for (let i = 0; i < lines.length; i++) {
    let line = lines[i].replace(/\t/g, ' ');
    if (i > 0) line = line.replace(/^ +/, '');
    if (i < lines.length - 1) line = line.replace(/ +$/, '');
    if (!line) continue;
    value += line;
    if (i < lines.length - 1) value += ' ';
  }
  return value;
}

export function transformTsx(source) {
  let i = 0;
  let out = '';
  let prev = 'start';

  function emit(text) {
    out += text;
  }
  function emitNewlines(text) {
    const count = newlineCount(text);
    if (count) emit('\n'.repeat(count));
  }
  function copyWhitespace() {
    while (i < source.length && /\s/.test(source[i])) {
      if (source[i] === '\r' && source[i + 1] === '\n') {
        emit('\n');
        i += 2;
      } else {
        emit(source[i] === '\r' ? '\n' : source[i]);
        i++;
      }
    }
  }
  function copyTagWhitespace() {
    while (i < source.length && /\s/.test(source[i])) {
      if (source[i] === '\r' && source[i + 1] === '\n') {
        emit('\n');
        i += 2;
      } else {
        if (source[i] === '\n' || source[i] === '\r') emit('\n');
        i++;
      }
    }
  }
  function copyString() {
    const quote = source[i++];
    emit(quote);
    while (i < source.length) {
      const ch = source[i++];
      emit(ch === '\r' ? '\n' : ch);
      if (ch === '\\') {
        if (i < source.length) emit(source[i++]);
        continue;
      }
      if (ch === quote) break;
    }
    prev = 'literal';
  }
  function copyTemplate() {
    emit(source[i++]);
    while (i < source.length) {
      const ch = source[i];
      if (ch === '\\') {
        emit(ch + (source[i + 1] ?? ''));
        i += 2;
        continue;
      }
      if (ch === '`') {
        emit(ch);
        i++;
        break;
      }
      if (ch === '$' && source[i + 1] === '{') {
        emit('${');
        i += 2;
        transformCode(true, 'start');
        if (source[i] === '}') {
          emit('}');
          i++;
        }
        continue;
      }
      emit(ch === '\r' ? '\n' : ch);
      i++;
    }
    prev = 'literal';
  }
  function copyRegex() {
    emit(source[i++]);
    let inClass = false;
    while (i < source.length) {
      const ch = source[i++];
      emit(ch === '\r' ? '\n' : ch);
      if (ch === '\\') {
        if (i < source.length) emit(source[i++]);
        continue;
      }
      if (ch === '[') inClass = true;
      else if (ch === ']') inClass = false;
      else if (ch === '/' && !inClass) break;
      else if (ch === '\n' || ch === '\r') break;
    }
    while (i < source.length && /[a-z]/i.test(source[i])) emit(source[i++]);
    prev = 'literal';
  }
  function copyComment() {
    if (source[i + 1] === '/') {
      while (i < source.length && source[i] !== '\n' && source[i] !== '\r') emit(source[i++]);
      return;
    }
    emit(source[i++]);
    emit(source[i++]);
    while (i < source.length) {
      if (source[i] === '*' && source[i + 1] === '/') {
        emit(source[i++]);
        emit(source[i++]);
        return;
      }
      emit(source[i] === '\r' ? '\n' : source[i]);
      i++;
    }
  }
  function jsxStarts() {
    if (source[i] !== '<' || !JSX_PREV.has(prev)) return false;
    const next = source[i + 1];
    return next === '>' || isNameStart(next);
  }
  function parseTextChild(prefix) {
    let raw = '';
    while (i < source.length && source[i] !== '<' && source[i] !== '{') raw += source[i++];
    const leading = raw.match(/^\s*/)?.[0] ?? '';
    const leadingNewlines = newlineCount(leading);
    const totalNewlines = newlineCount(raw);
    const cleaned = cleanText(raw);
    if (!cleaned) {
      emit('\n'.repeat(totalNewlines));
      return false;
    }
    emit('\n'.repeat(leadingNewlines));
    emit(prefix + JSON.stringify(cleaned));
    emit('\n'.repeat(totalNewlines - leadingNewlines));
    return true;
  }
  function parseElement() {
    i++; // <
    const fragment = source[i] === '>';
    let tagName = '';
    let custom = false;
    let intrinsic = false;
    if (fragment) {
      i++;
      emit('$(');
    } else {
      const start = i;
      while (i < source.length && /[A-Za-z0-9_$.-]/.test(source[i])) i++;
      tagName = source.slice(start, i);
      if (/^[a-z]/.test(tagName)) {
        intrinsic = true;
        const helper = TAG_HELPERS[tagName];
        emit(helper ? `${helper}(` : `$g(${JSON.stringify(tagName)},`);
      } else {
        custom = true;
        emit(`$C(${tagName},{`);
      }
    }
    let hasProps = custom;
    let attrCount = 0;
    let argsWritten = custom ? 1 : 0;
    let selfClosing = false;
    if (!fragment) {
      while (i < source.length) {
        copyTagWhitespace();
        if (source[i] === '/' && source[i + 1] === '>') {
          i += 2;
          selfClosing = true;
          break;
        }
        if (source[i] === '>') {
          i++;
          break;
        }
        if (source[i] === '{') {
          const spreadStart = i;
          i++;
          while (i < source.length && /\s/.test(source[i])) i++;
          if (!source.startsWith('...', i)) {
            throw new Error(`Unsupported JSX expression attribute at offset ${spreadStart}`);
          }
          i += 3;
          if (!hasProps) {
            emit('{');
            hasProps = true;
          }
          if (attrCount > 0) emit(',');
          attrCount++;
          emit('...');
          transformCode(true, 'start');
          if (source[i] === '}') i++;
          continue;
        }
        const nameStart = i;
        while (i < source.length && isAttrPart(source[i])) i++;
        const name = source.slice(nameStart, i);
        if (!name) throw new Error(`Unexpected JSX attribute at offset ${i}`);
        if (!hasProps) {
          emit('{');
          hasProps = true;
        }
        if (attrCount > 0) emit(',');
        attrCount++;
        emit(/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(name) ? name : JSON.stringify(name));
        let gap = '';
        while (i < source.length && /\s/.test(source[i])) gap += source[i++];
        emitNewlines(gap);
        if (source[i] === '=') {
          i++;
          emit(':');
          let after = '';
          while (i < source.length && /\s/.test(source[i])) after += source[i++];
          emitNewlines(after);
          if (source[i] === '"' || source[i] === "'") {
            const quote = source[i++];
            let value = '';
            while (i < source.length && source[i] !== quote) value += source[i++];
            if (source[i] === quote) i++;
            emit(JSON.stringify(value));
            emitNewlines(value);
          } else if (source[i] === '{') {
            i++;
            transformCode(true, 'start');
            if (source[i] === '}') i++;
          } else {
            throw new Error(`Unexpected JSX attribute value at offset ${i}`);
          }
        } else {
          emit(':true');
        }
      }
    }
    if (intrinsic) {
      if (hasProps) {
        emit('}');
        argsWritten = 1;
      }
    } else if (custom) {
      emit('}');
    }
    if (selfClosing) {
      emit(')');
      return;
    }
    while (i < source.length) {
      if (source[i] === '<' && source[i + 1] === '/') {
        i += 2;
        if (fragment) {
          copyTagWhitespace();
        } else {
          const closeStart = i;
          while (i < source.length && /[A-Za-z0-9_$.-]/.test(source[i])) i++;
          const closing = source.slice(closeStart, i);
          if (closing !== tagName) {
            throw new Error(`Mismatched JSX closing tag ${closing} for ${tagName}`);
          }
          let trailing = '';
          while (i < source.length && /\s/.test(source[i])) trailing += source[i++];
          emitNewlines(trailing);
        }
        if (source[i] === '>') i++;
        emit(')');
        return;
      }
      if (source[i] === '<') {
        emit(argsWritten > 0 ? ',' : '');
        argsWritten++;
        parseElement();
        continue;
      }
      if (source[i] === '{') {
        const commentOnly = commentOnlyContainer(source.slice(i + 1));
        if (commentOnly) {
          emit('\n'.repeat(newlineCount(commentOnly)));
          i += 1 + commentOnly.length;
          continue;
        }
        emit(argsWritten > 0 ? ',' : '');
        argsWritten++;
        i++;
        transformCode(true, 'start');
        if (source[i] === '}') i++;
        continue;
      }
      const start = i;
      if (parseTextChild(argsWritten > 0 ? ',' : '')) argsWritten++;
      if (i === start) throw new Error(`JSX parser stalled at offset ${i}`);
    }
    throw new Error(`Unterminated JSX element ${tagName || '<>'}`);
  }

  function transformCode(stopBrace = false, initialPrev = 'start') {
    let depth = 0;
    prev = initialPrev;
    while (i < source.length) {
      const ch = source[i];
      if (ch === '}' && stopBrace && depth === 0) break;
      if (/\s/.test(ch)) {
        copyWhitespace();
        continue;
      }
      if (ch === '"' || ch === '\'') {
        copyString();
        continue;
      }
      if (ch === '`') {
        copyTemplate();
        continue;
      }
      if (ch === '/' && (source[i + 1] === '/' || source[i + 1] === '*')) {
        copyComment();
        continue;
      }
      if (ch === '/' && REGEX_PREV.has(prev)) {
        copyRegex();
        continue;
      }
      if (jsxStarts()) {
        parseElement();
        prev = 'jsx';
        continue;
      }
      if (isNameStart(ch)) {
        const start = i;
        while (i < source.length && isNamePart(source[i])) i++;
        const word = source.slice(start, i);
        emit(word);
        prev = ['return', 'case', 'throw', 'else', 'do', 'yield', 'await'].includes(word)
          ? word : 'identifier';
        continue;
      }
      if (/[0-9]/.test(ch)) {
        const start = i;
        while (i < source.length && /[0-9a-fA-FxXoObBn._]/.test(source[i])) i++;
        emit(source.slice(start, i));
        prev = 'literal';
        continue;
      }
      if (ch === '{') {
        depth++;
        emit(ch);
        i++;
        prev = '{';
        continue;
      }
      if (ch === '}') {
        depth--;
        emit(ch);
        i++;
        prev = '}';
        continue;
      }
      if ('()[],;:'.includes(ch)) {
        emit(ch);
        i++;
        prev = ch;
        continue;
      }
      const op = MULTI_OPS.find((candidate) => source.startsWith(candidate, i));
      if (op) {
        emit(op);
        i += op.length;
        prev = op;
        continue;
      }
      emit(ch);
      i++;
      prev = ch;
    }
  }

  transformCode();
  return out;
}

export function padTransformedLines(original, transformed) {
  const originalLines = original.split('\n');
  const transformedLines = transformed.split('\n');
  if (originalLines.length !== transformedLines.length) {
    throw new Error(`Line count changed: ${originalLines.length} -> ${transformedLines.length}`);
  }
  return transformedLines.map((line, index) => {
    const limit = originalLines[index].replace(/\r$/, '').length;
    if (line.length > limit) {
      throw new Error(`Line ${index + 1} grew from ${limit} to ${line.length}: ${line}`);
    }
    return line.padEnd(limit, ' ');
  }).join('\n');
}
