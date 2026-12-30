import type { KnowledgePointTarget } from "../../lib/types";

export default function KnowledgePointOptions({ targets, value }: {
  targets: KnowledgePointTarget[];
  value: string;
}) {
  const groups = new Map<string, KnowledgePointTarget[]>();
  for (const target of targets) {
    const group = groups.get(target.document_id);
    if (group) group.push(target);
    else groups.set(target.document_id, [target]);
  }
  return (
    <>
      <option value="">{value ? "解除关联" : "未关联"}</option>
      {value && !targets.some((t) => t.id === value) && (
        <option disabled value={value}>原关联暂不可用</option>
      )}
      {Array.from(groups, ([id, points]) => (
        <optgroup key={id} label={points[0].document_title}>
          {points.map((point) => (
            <option key={point.id} value={point.id}>{point.title}</option>
          ))}
        </optgroup>
      ))}
    </>
  );
}
