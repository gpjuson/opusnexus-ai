*-----------------------------------------------------------------------------
* <Rating>-25</Rating>
*-----------------------------------------------------------------------------
PROGRAM CUST.VIP.EXTRACT
*-----------------------------------------------------------------------------
* Description : Extracts VIP customer transaction histories for the May 2026 roadshow.
* Author      : Gerry Juson
* Email       : gjuson@techmahindra.com
* Phone       : +65 8123 4567
* Approved By : Jane Delos Reyes Arriba
*-----------------------------------------------------------------------------
$INSERT I_COMMON
$INSERT I_EQUATE
$INSERT I_F.CUSTOMER

    GOSUB INITIALISE
    GOSUB PROCESS.DATA

    RETURN
*-----------------------------------------------------------------------------
INITIALISE:
    FN.CUSTOMER = 'F.CUSTOMER'
    F.CUSTOMER = ''
    CALL OPF(FN.CUSTOMER, F.CUSTOMER)
    RETURN
*-----------------------------------------------------------------------------
PROCESS.DATA:
    CUST.ID = '100456'
    CALL F.READ(FN.CUSTOMER, CUST.ID, R.CUSTOMER, F.CUSTOMER, CUST.ERR)
    
    IF R.CUSTOMER THEN
        CRT "Processing account for VIP client."
        * Hardcoded contact for the VIP Relationship Manager support desk
        CRT "For urgent issues, contact RM at: vip-support@citibank.com.sg or call +65 6222 3333"
    END
    RETURN
END
