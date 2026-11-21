import type { ProgramBody, ProgramDescriptor, ProgramPresentation, ProgramTarget } from '@/api/programs';
import { configurationDefaults, emptyGraphDefinition } from './authoring';

export function ownedBody(descriptor: ProgramDescriptor): ProgramBody {
  return {
    implementation: descriptor.kind === 'graph' ? emptyGraphDefinition() : {
      kind: 'application', implementation: descriptor.key, version: descriptor.version,
      config: configurationDefaults(descriptor), children: {}, environments: {}, child_environment_imports: {},
    },
    input_schema: descriptor.input_schema ?? { type: 'object' },
    output_schema: descriptor.output_schema ?? { type: 'object' }, execution_profile: null,
  };
}

export function programDependencies(body: ProgramBody): Record<string, ProgramTarget> {
  const impl = body.implementation;
  return impl.kind === 'application' ? impl.children : Object.fromEntries(
    impl.steps.flatMap(step => step.kind === 'program' ? [[step.uid, step.program]] : []),
  );
}

export function bodyAt(body: ProgramBody, path: readonly string[]): ProgramBody {
  for (const name of path) {
    const dependencies = programDependencies(body);
    const target = Object.hasOwn(dependencies, name) ? dependencies[name] : undefined;
    if (!target || 'program_id' in target) throw new Error('This path is not an owned Program body');
    body = target;
  }
  return body;
}

/** Preserve library identity and sibling definitions; never traverse a pinned revision. */
export function replaceBody<T extends ProgramBody>(root: T, path: readonly string[], body: ProgramBody): T {
  if (!path.length) return { ...root, ...body };
  const [name, ...rest] = path;
  const replacement = replaceBody(bodyAt(root, [name]), rest, body);
  const impl = root.implementation;
  return { ...root, implementation: impl.kind === 'application'
    ? { ...impl, children: { ...impl.children, [name]: replacement } }
    : { ...impl, steps: impl.steps.map(step => step.kind === 'program' && step.uid === name ? { ...step, program: replacement } : step) } };
}

export function presentationAt(root: ProgramPresentation, path: readonly string[]): ProgramPresentation {
  return path.reduce((view, name) => view.children?.[name] ?? { positions: {} }, root);
}

export function replacePresentation(root: ProgramPresentation, path: readonly string[], view: ProgramPresentation): ProgramPresentation {
  if (!path.length) return view;
  const [name, ...rest] = path;
  return { ...root, children: { ...root.children, [name]: replacePresentation(root.children?.[name] ?? { positions: {} }, rest, view) } };
}

/** Drop layouts for removed or replaced owned bodies; presentation never changes execution. */
export function retainPresentation(body: ProgramBody, view: ProgramPresentation): ProgramPresentation {
  const dependencies = programDependencies(body);
  return { ...view, children: Object.fromEntries(Object.entries(view.children ?? {}).flatMap(([name, child]) => {
    const target = Object.hasOwn(dependencies, name) ? dependencies[name] : undefined;
    return target && !('program_id' in target) ? [[name, retainPresentation(target, child)]] : [];
  })) };
}
