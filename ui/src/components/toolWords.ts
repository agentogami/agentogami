/** The names the build card uses for a tool, the same in every part of it: what the host says the tool is called (`tool_names`: the short
 * description its own document or the Brain gave it), else its id in words (`get_task_project` is "get task project", `userId` "user id";
 * agentogami/hosts/build_checks.py `humanised` says the same). A name that is not one identifier is a person's own and stays as it is. */
const IDENTIFIER = /^[A-Za-z0-9]+(?:[._-]+[A-Za-z0-9]+)*$/;

export function humanised(name: string): string {
  if (!IDENTIFIER.test(name)) return name;
  return name.replace(/[._-]+/g, ' ').replace(/([a-z0-9])(?=[A-Z])/g, '$1 ').split(' ')
    .map(word => word.length > 1 && word === word.toUpperCase() ? word : word.toLowerCase()).join(' ');
}

export function toolWords(name: string, names: Readonly<Record<string, string>>): string {
  return Object.hasOwn(names, name) ? names[name] : humanised(name);
}
