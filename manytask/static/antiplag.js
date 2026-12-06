const preset = document.querySelector('#preset');
const mode = document.querySelector('#mode');
const condition = document.querySelector('#condition');
const parameters = document.querySelector('#preset-parameters');
const argumentsInput = document.querySelector('#args');

function updatePreset(changed) {
    const { modes, condition: defaultCondition, parameters: names } = preset.selectedOptions[0].dataset;
    const allowed = modes?.split(',');
    for (const option of mode.options) {
        option.disabled = Boolean(allowed && !allowed.includes(option.value));
    }
    if (mode.selectedOptions[0]?.disabled) {
        mode.value = allowed[0];
    }
    if (changed) {
        condition.value = defaultCondition ?? 'value > 0';
    }
    parameters.textContent = names ? `Параметры пресета: ${names}` : '';
    argumentsInput.placeholder = {
        banwords: "words=['запрещённый текст']",
        regex: "pattern=r'\\b(eval|exec)\\('",
        moss: "language='cc', ignore_limit=1000000",
    }[preset.value] ?? '';
}

preset?.addEventListener('change', () => updatePreset(true));
if (preset) updatePreset(false);
