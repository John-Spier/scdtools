PadData:        equ $A10003
PadControl:     equ $A10009
PauseCommand:   equ $A1201A
NavCommand:     equ $A1201C
NavNext:        equ 1
NavPrevious:    equ 2

;; Controller bits after ReadPad, 1 = pressed
ButtonC:        equ $80
ButtonB:        equ $40
ButtonStart:    equ $20
ButtonA:        equ $10
ButtonRight:    equ $08
ButtonLeft:     equ $04

StartMainCPU:
	;; Keep the original Cinepak VDP setup.
	JSR      MainPlay+$FC(pc)
	MOVEA.L  #$C00000,A0
	MOVE.W   #$8238,4(A0)
	MOVE.W   #$8B00,4(A0)
	MOVE.W   #$857C,4(A0)
	MOVE.W   #$8D3F,4(A0)
	MOVE.W   #0,(PauseCommand).L
	MOVE.W   #0,(NavCommand).L
	MOVE.B   #$40,(PadControl).L
MainCPULoop:
	;; MainPlay returns after each film closes. Start it again for the
	;; next film the sub CPU opens. The last frame stays in VRAM.
	PEA      ReadButtons(pc)
	JSR      MainPlay(pc)
	ADDQ.L   #4,A7
	BRA.S    MainCPULoop

MainPlay:
	incbin   MAINPLAY.BIN

ReadButtons:
	;; Called from the Cinepak VBlank handler, which saves D0-D7/A0-A5.
	;; TH low reads A/Start, TH high reads B/C and the d-pad. Allow the
	;; lines to settle.
	MOVE.B   #0,(PadData).L
	NOP
	NOP
	MOVE.B   (PadData).L,D0
	MOVE.B   #$40,(PadData).L
	NOP
	NOP
	MOVE.B   (PadData).L,D1
	ANDI.B   #$30,D0
	MOVE.B   D1,D2
	LSL.B    #2,D2
	ANDI.B   #$C0,D2
	OR.B     D2,D0
	ANDI.B   #$0C,D1
	OR.B     D1,D0
	EORI.B   #$FC,D0

	;; Act once per button press.
	LEA      PreviousButtons(pc),A0
	MOVE.B   (A0),D1
	MOVE.B   D0,(A0)
	NOT.B    D1
	AND.B    D1,D0
	BEQ.S    ReadButtonsDone

	MOVEQ    #NavNext,D2
	MOVE.B   D0,D1
	ANDI.B   #ButtonRight|ButtonC,D1
	BNE.S    SendNavRequest
	MOVEQ    #NavPrevious,D2
	MOVE.B   D0,D1
	ANDI.B   #ButtonLeft|ButtonB,D1
	BNE.S    SendNavRequest
	ANDI.B   #ButtonA|ButtonStart,D0
	BEQ.S    ReadButtonsDone
	EORI.W   #1,(PauseCommand).L
ReadButtonsDone:
	RTS

SendNavRequest:
	;; Unpause first so the sub CPU leaves its pause loop, then publish
	;; the request with a new sequence number in the high byte.
	MOVE.W   #0,(PauseCommand).L
	LEA      NavSequence(pc),A0
	ADDQ.B   #1,(A0)
	MOVE.B   (A0),D1
	LSL.W    #8,D1
	MOVE.B   D2,D1
	MOVE.W   D1,(NavCommand).L
	RTS

NavSequence:
	dc.b     0
PreviousButtons:
	;; Ignore buttons held when entering the player from the BIOS.
	dc.b     $FC
	even
