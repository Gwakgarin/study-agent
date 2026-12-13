// Shown wherever someone starts using Recap: the guest's first screen, sign-up and saving a guest.
// Matches what src/reqlog.py keeps (question, search results, gate, timing; 90 days).
export const CONSENT_TEXT =
  "Recap은 서비스 개선을 위해 질문 내용과 사용 기록(검색 결과, 답변 여부, 응답 시간 등)을 계정과 연결해 최대 90일 보관합니다. 기록은 개발자 본인만 확인하고, 인터뷰에서 본인 사용 기록을 함께 볼 수 있습니다. 삭제를 원하시면 알려주세요. 바로 지워드립니다.";

export default function ConsentNotice() {
  return <p className="consent-note">{CONSENT_TEXT}</p>;
}
