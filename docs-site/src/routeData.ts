import { defineRouteMiddleware } from '@astrojs/starlight/route-data';
import { heroCranes } from './cranes';
import { LOCALES } from '../locales.mjs';

// The home page's hero buttons are written as site paths ("/quickstart/"). Starlight uses them as they are, so the
// site's base path is added here: moving the site (site.config.mjs) then needs no change to the page.
export const onRequest = defineRouteMiddleware((context) => {
  const hero = context.locals.starlightRoute.entry.data.hero;
  const base = import.meta.env.BASE_URL.replace(/\/$/, '');
  for (const action of hero?.actions ?? []) {
    if (action.link.startsWith('/') && !action.link.startsWith(`${base}/`)) action.link = base + action.link;
  }
  // The home page's hero picture (cranes rising from an open book) is built here, because the page's front matter can hold only text.
  // Starlight gives the site's root page an empty id ("" is the home page; the 404 page has a hero too, and keeps it as it is).
  // A language's own home page has the language code as its id ("ko", "fr" and so on).
  const { id } = context.locals.starlightRoute.entry;
  if (hero && (id === '' || id in LOCALES)) hero.image = { html: heroCranes() };
});
