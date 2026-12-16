import { render } from "@testing-library/react";
import { renderMarkdownLinks } from "./renderMarkdownLinks";

const renderText = (text: string) =>
  render(<p>{renderMarkdownLinks(text)}</p>).container.querySelector("p")!;

test("turns a Markdown link into a link", () => {
  const p = renderText("Voir [le PLU](https://example.fr/plu.pdf) ici");
  const link = p.querySelector("a")!;
  expect(link.getAttribute("href")).toBe("https://example.fr/plu.pdf");
  expect(link.textContent).toBe("le PLU");
  expect(p.textContent).toBe("Voir le PLU ici");
});

test("keeps balanced parentheses inside the url", () => {
  const p = renderText("[Arrêté](https://example.fr/doc_(v2).pdf) en vigueur");
  expect(p.querySelector("a")!.getAttribute("href")).toBe(
    "https://example.fr/doc_(v2).pdf",
  );
  expect(p.textContent).toBe("Arrêté en vigueur");
});

test("a link inside parentheses does not swallow the closing one", () => {
  const p = renderText("PLU ([règlement](https://example.fr/r.pdf))");
  expect(p.querySelector("a")!.getAttribute("href")).toBe(
    "https://example.fr/r.pdf",
  );
  expect(p.textContent).toBe("PLU (règlement)");
});

test("leaves unsafe urls as plain text", () => {
  const p = renderText("[Format Lien](url)");
  expect(p.querySelector("a")).toBeNull();
  expect(p.textContent).toBe("[Format Lien](url)");
});
