// Evolux Obras - abre o formulário INTERNO de feedback (POST /api/v1/feedback -> tabela oe_feedback).
// Qualquer componente pode pedir a abertura; o AppLayout monta o diálogo e escuta o evento.

export type FeedbackCategory = 'bug' | 'idea' | 'general';

export const OPEN_FEEDBACK_EVENT = 'oe:open-feedback';

export function openFeedbackDialog(category: FeedbackCategory = 'general'): void {
  window.dispatchEvent(new CustomEvent<FeedbackCategory>(OPEN_FEEDBACK_EVENT, { detail: category }));
}
