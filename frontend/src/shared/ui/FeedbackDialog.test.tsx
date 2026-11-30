// Evolux Obras - o feedback fica na plataforma: o formulário interno grava em /v1/feedback
// e não oferece nenhum caminho para o fornecedor (GitHub / site externo).
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const apiPost = vi.hoisted(() => vi.fn());
vi.mock('@/shared/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/shared/lib/api')>();
  return { ...actual, apiPost };
});

import { FeedbackDialog } from './FeedbackDialog';
import { OPEN_FEEDBACK_EVENT, openFeedbackDialog } from '@/shared/lib/feedbackDialog';
import { FeedbackButton } from '@/app/layout/Header';

function renderDialog(initialCategory?: 'bug' | 'idea' | 'general') {
  return render(
    <MemoryRouter initialEntries={['/projects']}>
      <FeedbackDialog open onClose={() => {}} initialCategory={initialCategory} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  apiPost.mockReset();
  apiPost.mockResolvedValue({ status: 'received' });
});

describe('FeedbackDialog interno', () => {
  it('envia para /v1/feedback com categoria, assunto, descrição e a página atual', async () => {
    renderDialog('bug');
    fireEvent.change(screen.getByPlaceholderText('Brief summary...'), { target: { value: 'Botão não responde' } });
    fireEvent.change(screen.getByPlaceholderText(/Tell us what happened/), {
      target: { value: 'Cliquei em salvar e nada aconteceu na tela.' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Send Feedback/ }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledTimes(1));
    const [path, body] = apiPost.mock.calls[0];
    expect(path).toBe('/v1/feedback');
    expect(body).toMatchObject({ category: 'bug', subject: 'Botão não responde', page_path: '/projects' });
  });

  it('não oferece caminho para o fornecedor (GitHub / site externo)', () => {
    const { container } = renderDialog();
    expect(screen.queryByText(/GitHub/i)).toBeNull();
    expect(container.querySelector('a[href*="github.com"], a[href*="openconstructionerp.com"]')).toBeNull();
  });

  it('openFeedbackDialog dispara o evento que o AppLayout escuta, com a categoria', () => {
    const seen: string[] = [];
    const handler = (e: Event) => seen.push((e as CustomEvent<string>).detail);
    window.addEventListener(OPEN_FEEDBACK_EVENT, handler);
    openFeedbackDialog('idea');
    openFeedbackDialog();
    window.removeEventListener(OPEN_FEEDBACK_EVENT, handler);
    expect(seen).toEqual(['idea', 'general']);
  });
});

describe('Botão Enviar feedback do cabeçalho', () => {
  it('é visível sem depender de flags e abre o diálogo interno (evento), sem abrir link externo', () => {
    const seen: string[] = [];
    const handler = (e: Event) => seen.push((e as CustomEvent<string>).detail);
    window.addEventListener(OPEN_FEEDBACK_EVENT, handler);
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    render(<FeedbackButton />);
    fireEvent.click(screen.getByTestId('header-feedback-button'));
    window.removeEventListener(OPEN_FEEDBACK_EVENT, handler);
    expect(seen).toEqual(['general']);
    expect(open).not.toHaveBeenCalled();
    open.mockRestore();
  });
});
