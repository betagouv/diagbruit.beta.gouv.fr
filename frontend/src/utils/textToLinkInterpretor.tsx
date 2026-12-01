import { Fragment, type ReactNode } from "react";

const MARKDOWN_LINK = /\[([^\]]+)\]\(([^)\s]+)\)/g;

const SAFE_URL = /^(https?:\/\/|mailto:)/i;

export const textToLinkInterpretor = (text: string): ReactNode => {
  const nodes: ReactNode[] = [];
  let lastIndex = 0;

  for (const match of Array.from(text.matchAll(MARKDOWN_LINK))) {
    const [raw, label, url] = match;
    const index = match.index ?? 0;
    if (!SAFE_URL.test(url)) continue;

    if (index > lastIndex) nodes.push(text.slice(lastIndex, index));
    const isMail = url.toLowerCase().startsWith("mailto:");
    nodes.push(
      isMail ? (
        <a key={index} href={url}>
          {label}
        </a>
      ) : (
        <a
          key={index}
          href={url}
          target="_blank"
          rel="noopener noreferrer"
          title={`${label} - nouvelle fenêtre`}
        >
          {label}
        </a>
      ),
    );
    lastIndex = index + raw.length;
  }

  if (nodes.length === 0) return text;
  if (lastIndex < text.length) nodes.push(text.slice(lastIndex));
  return <Fragment>{nodes}</Fragment>;
};

export default textToLinkInterpretor;
