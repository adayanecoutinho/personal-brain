import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import mermaid from 'astro-mermaid';
import linksValidator from 'starlight-links-validator';
import { mermaidTheme } from './src/styles/mermaid-theme.mjs';

export default defineConfig({
  site: 'https://adayanecoutinho.github.io',
  base: '/personal-brain',
  integrations: [
    // Before Starlight: it has to turn the mermaid code blocks into diagrams first.
    // autoTheme off keeps one light theme, so a diagram looks the same in light and dark.
    mermaid({ theme: 'base', autoTheme: false, enableLog: false, mermaidConfig: mermaidTheme }),
    starlight({
      title: 'Personal Brain',
      description: 'A self-hosted MCP server that gives AI assistants a sourced, verifiable memory of personal records.',
      social: [
        { icon: 'github', label: 'GitHub', href: 'https://github.com/adayanecoutinho/personal-brain' },
      ],
      customCss: ['./src/styles/theme.css'],
      // Long code lines wrap, so no code block becomes a scroll area without a name.
      expressiveCode: { defaultProps: { wrap: true } },
      plugins: [linksValidator()],
      // The whole site. The pages are generated from the list in scripts/sync-content.mjs.
      sidebar: [{ label: 'Overview', slug: 'index' }, 'demo', 'architecture', 'decisions', 'quality'],
    }),
  ],
});
