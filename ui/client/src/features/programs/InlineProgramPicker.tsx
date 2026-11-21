import React, { useState } from 'react';
import type { ProgramBody, ProgramDescriptor } from '@/api/programs';
import { Button } from '@/components/ui/button';
import { ownedBody } from './owned-bodies';

export default function InlineProgramPicker({ catalog, disabled, onCreate }: {
  catalog: ProgramDescriptor[]; disabled: boolean; onCreate: (body: ProgramBody) => void;
}) {
  const [choice, setChoice] = useState('');
  const selected = catalog.find(item => JSON.stringify([item.key, item.version]) === choice);
  return <div className="space-y-2 rounded border border-dashed p-3">
    <label className="block text-sm">Create inline Program<select aria-label="Create inline Program" className="mt-1 block w-full rounded border bg-background p-2" value={choice} disabled={disabled} onChange={event => setChoice(event.target.value)}>
      <option value="">Choose coordinator</option>{catalog.map(item => <option key={JSON.stringify([item.key, item.version])} value={JSON.stringify([item.key, item.version])}>{item.name}</option>)}
    </select></label>
    <p className="text-xs text-muted-foreground">Saved and published inside this Program. No separate library entry is required.</p>
    <Button type="button" variant="outline" disabled={disabled || !selected} onClick={() => { if (selected) onCreate(ownedBody(selected)); }}>Create inline body</Button>
  </div>;
}
