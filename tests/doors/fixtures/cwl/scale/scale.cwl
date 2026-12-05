cwlVersion: v1.2
class: ExpressionTool
requirements:
  InlineJavascriptRequirement: {}
inputs:
  count:
    type: ['null', int]
outputs:
  score:
    type: float
expression: '${ return {score: (inputs.count || 0) * 1.5}; }'
