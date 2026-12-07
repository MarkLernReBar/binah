export function countLabel(count: number, singular: string, plural = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

export function readyContactActionLabel(readyCount: number, selectedCount: number): string {
  if (selectedCount === 0) return 'Select contacts to enroll';
  if (readyCount === 0) return 'No ready contacts';
  return `Enroll ${countLabel(readyCount, 'ready contact')}`;
}
